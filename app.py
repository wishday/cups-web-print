#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Web 打印服务 - 基于 Python Flask + CUPS
支持文档/图片上传、打印设置、队列管理
"""

from flask import Flask, render_template, request, jsonify, send_from_directory
import os
import urllib.request
import subprocess
import json
import uuid
from datetime import datetime
import threading
import time
import logging
import re
import shutil
import glob
import tempfile

from i18n import t, msg, get_request_lang

# 应用版本号：从根目录 version 文件读取（纯数字，如 1.8），显示时加 v 前缀
VERSION_PATTERN = re.compile(r'\d+(\.\d+)*')
# 版本号长度上限：正常版本号只有几个字符。限制长度可避免超长数字触发
# int() 的位数上限（Python 3.11+ 默认 4300 位）以及污染日志。
MAX_VERSION_LENGTH = 32


def _is_valid_version(version):
    """版本号必须是纯数字点分格式（如 1.86），且长度受限。"""
    if not version or version == 'unknown':
        return False
    text = str(version)
    return len(text) <= MAX_VERSION_LENGTH and bool(VERSION_PATTERN.fullmatch(text))


def _read_version():
    """读取本地版本号；文件缺失或格式不合法时返回 'unknown'。"""
    version_file = os.path.join(os.path.dirname(__file__), 'version')
    try:
        with open(version_file, 'r', encoding='utf-8') as f:
            # 只读必要长度，避免异常大的 version 文件整体读入内存
            value = f.read(MAX_VERSION_LENGTH + 1).strip()
    except OSError:
        return 'unknown'
    return value if _is_valid_version(value) else 'unknown'


APP_VERSION = _read_version()
DISPLAY_VERSION = f"v{APP_VERSION}" if APP_VERSION != 'unknown' else 'unknown'

# ---- 更新检查 ----
# 远程版本来源：GitHub 仓库根目录的 version 文件（与本地格式一致，纯数字）
# GitHub raw 为权威源（无缓存，始终最新）；gh-proxy 镜像代理 raw，作为 raw 不可达时的兜底
GITHUB_RAW_VERSION_URL = 'https://raw.githubusercontent.com/wishday/cups-web-print/main/version'
GITHUB_MIRROR_VERSION_URL = 'https://gh-proxy.com/https://raw.githubusercontent.com/wishday/cups-web-print/main/version'
UPDATE_CHECK_TIMEOUT = 10  # 单次请求超时（秒）
UPDATE_CHECK_RETRIES = 3   # 失败最大重试轮数（每轮先取权威源，再取镜像兜底）
UPDATE_CHECK_BACKOFF = 1   # 重试间隔（秒）
MAX_VERSION_RESPONSE_BYTES = 64      # 远程 version 文件允许的最大字节数

# 更新检查状态（模块级，线程安全）
update_check = {
    'status': 'idle',          # idle / checking / up-to-date / update-available / error
    'latest': None,            # 远程最新版本（纯数字）
    'checked_at': None,        # 检查完成时间
    'error_code': None,        # i18n 消息码，由 API 按请求语言渲染
}
update_check_lock = threading.Lock()


def _parse_version_tuple(version):
    """
    将版本号解析为整数元组用于比较，如 '1.10' -> (1, 10)。

    末尾的 0 会被忽略，'1.86.0' 与 '1.86' 视为同一版本。
    非法或超长输入返回 ()，避免 int() 因超长数字抛异常
    （Python 3.11+ 默认限制 4300 位数字）。
    """
    if not _is_valid_version(version):
        return ()
    parts = [int(x) for x in str(version).split('.')]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _fetch_version_from(url):
    """请求单个源获取版本号；成功返回纯数字字符串，失败或格式无效返回 None"""
    try:
        with urllib.request.urlopen(url, timeout=UPDATE_CHECK_TIMEOUT) as resp:
            # 版本文件只有几个字节，先看 Content-Length，避免上游异常时读取超大响应
            content_length = resp.headers.get('Content-Length')
            if content_length is not None:
                try:
                    if int(content_length) > MAX_VERSION_RESPONSE_BYTES:
                        logger.warning(f"远程版本文件过大，已忽略：{url}（Content-Length={content_length}）")
                        return None
                except ValueError:
                    pass
            # 多读 1 字节用于判断是否超限，避免把整个响应读进内存
            data = resp.read(MAX_VERSION_RESPONSE_BYTES + 1)
        if len(data) > MAX_VERSION_RESPONSE_BYTES:
            logger.warning(f"远程版本文件过大，已忽略：{url}")
            return None
        text = data.decode('utf-8', errors='replace').strip()
        if _is_valid_version(text):
            return text
        logger.warning(f"远程版本号格式无效：{url} -> {text[:MAX_VERSION_LENGTH]!r}")
    except Exception as e:
        logger.warning(f"获取远程版本失败：{url}：{e}")
    return None


def fetch_remote_version():
    """
    从远端获取版本号（权威源优先 + gh-proxy 镜像兜底，带超时与重试）

    每轮先请求 GitHub raw（无缓存、始终最新），失败则请求 gh-proxy 镜像。
    任一轮任一源取到版本号就立即返回，不会为了 raw 新鲜度跑满所有轮次。
    只有连续 UPDATE_CHECK_RETRIES 轮两个源都失败时才返回 None。
    镜像是第三方代理，可能不可用；返回值仍会做格式与长度校验。

    Returns:
        str: 远程版本号（纯数字），全部失败返回 None
    """
    for attempt in range(1, UPDATE_CHECK_RETRIES + 1):
        raw = _fetch_version_from(GITHUB_RAW_VERSION_URL)
        if raw:
            return raw
        mirror = _fetch_version_from(GITHUB_MIRROR_VERSION_URL)
        if mirror:
            return mirror
        if attempt < UPDATE_CHECK_RETRIES:
            time.sleep(UPDATE_CHECK_BACKOFF)
    return None


def check_for_updates():
    """
    后台任务：抓取远程版本并与本地版本对比，更新 update_check 状态。

    任何异常都会落到 error；finally 保证状态不会永久停留在 checking
    （否则 trigger_update_check 会永远跳过后续检查）。
    """
    try:
        # 本地版本无效时不参与比较，否则任何远程版本都会被判定为“有更新”
        if not _is_valid_version(APP_VERSION):
            logger.error(f"本地版本号无效（{APP_VERSION!r}），跳过更新检查")
            with update_check_lock:
                update_check.update({
                    'status': 'error',
                    'latest': None,
                    'checked_at': datetime.now().isoformat(),
                    'error_code': 'update.error.local_version',
                })
            return

        remote = fetch_remote_version()
        with update_check_lock:
            update_check['checked_at'] = datetime.now().isoformat()
            # 远端返回值必须再校验一次（防御：fetch 层异常/被绕过时也不能污染比较逻辑）
            if not _is_valid_version(remote):
                update_check.update({
                    'status': 'error',
                    'latest': None,
                    'error_code': 'update.error.network',
                })
                return
            update_check.update({'latest': remote, 'error_code': None})
            if _parse_version_tuple(remote) > _parse_version_tuple(APP_VERSION):
                update_check['status'] = 'update-available'
            else:
                update_check['status'] = 'up-to-date'
    except Exception as e:
        logger.error(f"检查更新失败：{e}")
        with update_check_lock:
            update_check.update({
                'status': 'error',
                'latest': None,
                'checked_at': datetime.now().isoformat(),
                'error_code': 'update.error.network',
            })
    finally:
        # 兜底：任何路径都不能停留在 checking
        with update_check_lock:
            if update_check['status'] == 'checking':
                update_check['status'] = 'error'
                update_check['error_code'] = update_check.get('error_code') or 'update.error.network'


def trigger_update_check():
    """每次页面打开时调用；若已有检查在进行则复用，否则启动后台检查"""
    with update_check_lock:
        if update_check['status'] == 'checking':
            return
        update_check['status'] = 'checking'
        update_check['error_code'] = None
    try:
        thread = threading.Thread(target=check_for_updates, daemon=True)
        thread.start()
    except Exception as e:
        # 线程没能启动（如线程数耗尽）时，check_for_updates 里的兜底不会执行，
        # 必须在这里复位状态，否则会永久停留在 checking。
        logger.error(f"启动更新检查线程失败：{e}")
        with update_check_lock:
            update_check['status'] = 'error'
            update_check['error_code'] = 'update.error.network'

# 导入 img2pdf（图片转 PDF 无损转换，非必需——有 LibreOffice 作为 fallback）
try:
    import img2pdf
    IMG2PDF_AVAILABLE = True
except ImportError:
    IMG2PDF_AVAILABLE = False

# 导入 IPP 客户端
try:
    from ipp_client import IPPTOOL_AVAILABLE
except ImportError:
    IPPTOOL_AVAILABLE = False

# 导入打印机在线检测模块
try:
    from printer_checker import check_printer_online, IPPTOOL_AVAILABLE as CHECKER_IPPTOOL_AVAILABLE
    IPPTOOL_AVAILABLE = IPPTOOL_AVAILABLE or CHECKER_IPPTOOL_AVAILABLE
except ImportError:
    check_printer_online = None

app = Flask(__name__)

app.config['UPLOAD_FOLDER'] = os.path.join(os.path.dirname(__file__), 'uploads')
app.config['PREVIEW_FOLDER'] = os.path.join(os.path.dirname(__file__), 'previews')
app.config['MAX_CONTENT_LENGTH'] = 100 * 1024 * 1024  # 100MB 最大文件
app.config['ALLOWED_EXTENSIONS'] = {'pdf', 'txt', 'doc', 'docx', 'ppt', 'pptx', 'xls', 'xlsx', 'rtf', 'jpg', 'jpeg', 'png', 'gif', 'bmp', 'svg'}

# 确保上传目录和预览目录存在
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
os.makedirs(app.config['PREVIEW_FOLDER'], exist_ok=True)

# 导入日志轮换处理器
from logging.handlers import RotatingFileHandler

# 配置日志（使用 RotatingFileHandler 自动轮换）
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# 创建轮换处理器：单文件最大 1MB，保留 5 个备份文件
rotating_handler = RotatingFileHandler(
    filename=os.path.join(os.path.dirname(__file__), 'app.log'),
    maxBytes=1*1024*1024,     # 1MB
    backupCount=5,            # 保留 5 个备份
    encoding='utf-8'
)
rotating_handler.setLevel(logging.INFO)

# 创建控制台处理器
console_handler = logging.StreamHandler()
console_handler.setLevel(logging.INFO)

# 设置格式
formatter = logging.Formatter(
    '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
rotating_handler.setFormatter(formatter)
console_handler.setFormatter(formatter)

# 添加处理器
logger.addHandler(rotating_handler)
logger.addHandler(console_handler)

# 存储打印任务状态
print_jobs = {}
print_jobs_lock = threading.Lock()  # 添加线程锁保护共享数据

# 已终止任务状态集合：这些任务不再被 monitor 跟踪，可被自动清理
JOB_TERMINAL_STATES = {'completed', 'sent', 'failed', 'timeout', 'unknown', 'error', 'cancelled'}
# 任务总数硬上限：超过时丢弃最旧的已终止任务，防止 print_jobs 无限增长
JOB_MAX_COUNT = 200


def _sanitize_job(job, lang=None):
    """返回不含内部绝对路径的 job 副本，并按查看者语言渲染任务消息。

    任务记录保存 message_code + message_params，而不是已渲染的字符串，
    这样同一个任务在中文页/英文页查看时都能显示对应语言。
    """
    j = dict(job)
    j.pop('actual_print_file', None)
    code = j.get('message_code')
    params = j.pop('message_params', None) or {}
    if code:
        j['message'] = t(code, lang, **params)
    return j


def _api_error(key, http_status=400, **params):
    """返回本地化错误文案 + 机器可读错误码。

    参数名用 http_status 而非 status：消息模板里可能有 {status} 占位符
    （如 error.file_in_use），避免与关键字参数冲突。
    """
    lang = get_request_lang()
    return jsonify({'error': t(key, lang, **params), 'error_code': key}), http_status


def _message_fields(code, **params):
    """生成任务消息字段：保存 code + params，响应时按查看者语言渲染。"""
    return {'message_code': code, 'message_params': params}


@app.errorhandler(413)
def handle_file_too_large(_error):
    """超过 MAX_CONTENT_LENGTH 时返回本地化 JSON，避免前端拿到 Flask 默认 HTML。"""
    limit_mb = app.config['MAX_CONTENT_LENGTH'] // (1024 * 1024)
    return _api_error('error.file_too_large', 413, limit_mb=limit_mb)


def _sweep_terminal_jobs():
    """任务总数超过上限时，丢弃最旧的已终止任务，维持 JOB_MAX_COUNT 上限。

    仅在打印提交（api_print）时触发：print_jobs 的唯一增长路径是 submit_print_job，
    因此无需在每个 /api/jobs 轮询中清退。已终止任务在终态切换时已清理 /tmp 临时文件，
    此处只移除内存中的 dict 项。
    """
    with print_jobs_lock:
        if len(print_jobs) <= JOB_MAX_COUNT:
            return
        terminal = sorted(
            ((jid, datetime.fromisoformat(j['timestamp'])) for jid, j in print_jobs.items()
             if j.get('status') in JOB_TERMINAL_STATES and j.get('timestamp')),
            key=lambda x: x[1])
        excess = len(print_jobs) - JOB_MAX_COUNT
        for jid, _ in terminal[:excess]:
            print_jobs.pop(jid, None)


# 上传取消令牌
_upload_tokens = {}
_upload_tokens_lock = threading.Lock()


def _register_upload_file(token, filepath):
    """注册上传文件路径，返回是否应终止"""
    with _upload_tokens_lock:
        entry = _upload_tokens.get(token)
        if not entry:
            return True
        entry['files'].append(filepath)
        if entry.get('cancelled'):
            return True
    return False


def _register_upload_files(token, filepaths):
    """批量注册上传文件路径，返回是否应终止"""
    with _upload_tokens_lock:
        entry = _upload_tokens.get(token)
        if not entry:
            return True
        entry['files'].extend(filepaths)
        if entry.get('cancelled'):
            return True
    return False


def _cleanup_upload(token):
    """清理 token 下所有已注册文件"""
    with _upload_tokens_lock:
        entry = _upload_tokens.pop(token, None)
    if not entry:
        return
    for path in entry.get('files', []):
        try:
            if os.path.exists(path):
                os.remove(path)
                logger.info(f"已清理取消上传的残留文件：{path}")
        except Exception as e:
            logger.warning(f"清理残留文件失败：{path}, {e}")

def _lpstat(args, timeout=5):
    """执行 lpstat 并强制英文输出，避免 locale 影响解析"""
    return subprocess.run(
        ['lpstat'] + args,
        capture_output=True, text=True, timeout=timeout,
        env={**os.environ, 'LC_ALL': 'C'}
    )


def _parse_printer_state(lpstat_output):
    """
    将 lpstat -p 输出统一解析为 idle / printing / disabled / unknown。

    CUPS 的实际输出为：
    - "printer X is idle.  enabled since ..."
    - "printer X now printing X-123.  enabled since ..."
    - "printer X disabled since ... -"
    """
    text = (lpstat_output or '').lower()
    if 'disabled' in text:
        return 'disabled'
    if 'now printing' in text:
        return 'printing'
    if 'is idle' in text:
        return 'idle'
    return 'unknown'


# 自动恢复 CUPS 队列：记录每台打印机上次尝试恢复的时间，避免前端轮询时反复执行
_printer_recover_lock = threading.Lock()
_printer_last_recover_attempt = {}
PRINTER_RECOVER_COOLDOWN = 60  # 同一台打印机两次自动恢复的最小间隔（秒）


def enable_printer_queue(printer_name):
    """
    重新启用被 CUPS 停用的打印队列。

    打印过程中打印机断电/断网时，CUPS 后端会报错并按错误策略停用队列
    （printers.conf 中记录 State Stopped），重启 cupsd 会重新加载该状态，
    因此重启服务并不能恢复。cupsenable 发送 Resume-Printer 清除停用状态，
    cupsaccept 确保队列继续接受任务。
    """
    errors = []
    for command in ('cupsenable', 'cupsaccept'):
        try:
            result = subprocess.run(
                [command, printer_name],
                capture_output=True, text=True, timeout=10,
                env={**os.environ, 'LC_ALL': 'C'}
            )
            if result.returncode != 0:
                errors.append(f"{command}: {(result.stderr or result.stdout).strip()}")
        except Exception as e:
            errors.append(f"{command}: {e}")

    if errors:
        logger.warning(f"重新启用打印机 {printer_name} 失败：{'; '.join(errors)}")
        return False

    logger.info(f"已重新启用打印机 {printer_name} 的 CUPS 队列")
    return True


def try_recover_disabled_printer(printer_name):
    """打印机在线但队列被停用时自动恢复（带冷却时间）"""
    now = time.time()
    with _printer_recover_lock:
        if now - _printer_last_recover_attempt.get(printer_name, 0) < PRINTER_RECOVER_COOLDOWN:
            return False
        _printer_last_recover_attempt[printer_name] = now
    return enable_printer_queue(printer_name)


def _recover_cooldown_active(printer_name):
    """冷却期内直接跳过，避免每次都先做昂贵的在线探测"""
    with _printer_recover_lock:
        return time.time() - _printer_last_recover_attempt.get(printer_name, 0) < PRINTER_RECOVER_COOLDOWN


def is_safe_path(base_path, target_path):
    """
    检查目标路径是否在基础路径内，防止路径遍历攻击

    Args:
        base_path: 允许访问的基础目录
        target_path: 目标路径

    Returns:
        bool: 安全返回True，不安全返回False
    """
    # 规范化路径，解析所有符号链接和相对路径
    base_abs = os.path.abspath(base_path)
    target_abs = os.path.abspath(target_path)

    # 检查目标路径是否以基础路径开头
    return target_abs.startswith(base_abs + os.sep) or target_abs == base_abs


def get_printer_uri(printer_name):
    """
    获取打印机URI

    Args:
        printer_name: 打印机名称

    Returns:
        打印机URI字符串，如果失败返回None
    """
    try:
        result = _lpstat(['-p', printer_name, '-v'])

        if result.returncode != 0:
            logger.error(f"获取打印机URI失败: {result.stderr}")
            return None

        printer_uri = None
        for line in result.stdout.split('\n'):
            match = re.search(r'device\s+for\s+' + re.escape(printer_name) + r':\s*(\S+)', line)
            if match:
                printer_uri = match.group(1).strip()
                break

        return printer_uri

    except subprocess.TimeoutExpired:
        logger.error(f"获取打印机URI超时")
        return None
    except Exception as e:
        logger.error(f"获取打印机URI失败: {e}")
        return None


def is_ipp_waitjob_enabled(printer_name):
    """
    判断该队列是否具备“打印机出纸完成后再结束任务”的前提。

    CUPS 的 IPP backend 默认 waitjob=1，会轮询打印机的 Get-Job-Attributes，
    直到打印机报告终态才退出；此时本地任务才离开活动队列。
    非 ipp:// 队列（usb/socket/lpd）或 URI 带 waitjob=off 时，数据发完即算完成，
    无法据此确认纸张已经打完。
    """
    uri = get_printer_uri(printer_name)
    if not uri:
        return False
    if not re.match(r'^ipps?://', uri, re.IGNORECASE):
        return False
    return re.search(r'[?&+]waitjob=(?:off|no|false|0)(?:[&+]|$)', uri, re.IGNORECASE) is None


def get_single_printer_status(printer_name, timeout=5):
    """
    获取单台打印机的在线状态（只探测这一台，不探测其他打印机）

    Args:
        printer_name: 打印机名称
        timeout: 超时时间（秒），默认 5 秒

    Returns:
        dict: {
            'name': str,
            'status': str,
            'online_status': str,
            'uri': str or None
        }
    """
    try:
        # 1. 获取打印机 URI
        printer_uri = get_printer_uri(printer_name)
        
        if not printer_uri:
            # 打印机不存在或获取 URI 失败，返回 None 以便上层返回 404
            return None
        
        # 2. 获取 CUPS 队列状态
        status = 'unknown'
        try:
            result = _lpstat(['-p', printer_name])
            if result.returncode == 0:
                status = _parse_printer_state(result.stdout)
        except Exception as e:
            logger.warning(f"获取打印机 {printer_name} 队列状态失败：{e}")
        
        # 3. 使用协议级探测检查打印机是否真实在线（只探测这一台）
        online_status = 'unknown'
        if check_printer_online:
            try:
                probe_result = check_printer_online(printer_uri, timeout=timeout)
                if probe_result.get('online'):
                    online_status = 'online'
                else:
                    online_status = 'offline'
                logger.debug(f"打印机 {printer_name} 在线检测：{probe_result}")
            except Exception as e:
                logger.warning(f"打印机 {printer_name} 在线检测失败：{e}")
                online_status = 'unknown'
        
        return {
            'name': printer_name,
            'status': status,
            'online_status': online_status,
            'uri': printer_uri
        }
        
    except Exception as e:
        logger.error(f"获取单台打印机状态失败：{printer_name}, 错误：{e}")
        return {
            'name': printer_name,
            'status': 'unknown',
            'online_status': 'unknown',
            'uri': None
        }

def get_safe_path(base_path, filename):
    """
    获取安全的文件路径，防止路径遍历攻击

    Args:
        base_path: 允许访问的基础目录
        filename: 文件名

    Returns:
        str: 安全的文件路径，如果不安全返回None
    """
    # 移除所有路径遍历字符
    filename = os.path.basename(filename)

    # 拼接完整路径
    filepath = os.path.join(base_path, filename)

    # 检查路径安全性
    if is_safe_path(base_path, filepath):
        return filepath
    else:
        logger.warning(f"检测到潜在的路径遍历攻击: {filename}")
        return None


def safe_filename(filename, allowed_extensions):
    """
    自定义安全文件名处理，保留中文等非ASCII字符

    Args:
        filename: 原始文件名
        allowed_extensions: 允许的扩展名集合

    Returns:
        str: 安全的文件名；若文件名无效或扩展名不被允许则返回 None
    """
    # 1. 移除路径部分，只保留文件名
    filename = os.path.basename(filename)

    # 2. 空文件名直接拒绝
    if not filename:
        return None

    # 3. 提取并验证扩展名
    name_part, ext = os.path.splitext(filename)
    ext = ext.lower()

    # 如果无扩展名或扩展名不在允许列表中，直接拒绝
    if not ext or ext.lstrip('.') not in allowed_extensions:
        return None

    # 4. 清理文件名中的非法字符（保留中文、英文、数字、下划线、连字符、空格、括号等）
    # 移除路径分隔符；控制字符（含换行/制表符）统一过滤，避免污染日志和 CUPS 标题
    illegal_chars = ['/', '\\', ':', '*', '?', '"', '<', '>', '|', '[', ']', ';']
    safe_name = name_part
    for char in illegal_chars:
        safe_name = safe_name.replace(char, '')
    safe_name = re.sub(r'[\x00-\x1f\x7f-\x9f]', '', safe_name)

    # 移除 '..' 防止路径遍历
    safe_name = safe_name.replace('..', '')
    # 去掉首尾的点和空格，避免隐藏文件及 Windows 共享上的异常文件名
    safe_name = safe_name.strip(' .')

    # 5. 如果文件名为空，直接拒绝
    if not safe_name:
        return None

    # 6. 按 UTF-8 字节数限制长度（200 字节为时间戳和扩展名预留空间，
    #    避免 200 个中文字符超过 255 字节触发 ENAMETOOLONG）
    max_bytes = 200
    if len(safe_name.encode('utf-8')) > max_bytes:
        safe_name = safe_name.encode('utf-8')[:max_bytes].decode('utf-8', 'ignore').rstrip(' .')
        if not safe_name:
            return None

    return f"{safe_name}{ext}"


def allowed_file(filename):
    """检查文件扩展名是否允许"""
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in app.config['ALLOWED_EXTENSIONS']

def is_image_file(filename):
    """检查是否为图片文件"""
    image_extensions = {'jpg', 'jpeg', 'png', 'gif', 'bmp', 'svg'}
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in image_extensions

def is_document_file(filename):
    """检查是否为文档文件（非PDF）"""
    doc_extensions = {'txt', 'doc', 'docx', 'ppt', 'pptx', 'xls', 'xlsx', 'rtf'}
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in doc_extensions



def is_valid_pdf(pdf_path):
    """
    检查 PDF 文件是否完整可读

    转换进程（LibreOffice / pdftk）被超时 kill 时，可能已在磁盘上留下只写了
    一半的 PDF。仅凭 os.path.exists 无法识别这种截断文件，若不加校验就会被
    get_printable_file() 当作有效文件送去打印机，打出损坏内容。

    校验 PDF 的两个结构标记：
    - 文件开头的 %PDF- magic bytes
    - 文件尾部的 %%EOF 结束标记（PDF 规范要求的最后一个标记）

    Args:
        pdf_path: PDF 文件路径

    Returns:
        bool: 文件存在且结构完整返回 True
    """
    try:
        size = os.path.getsize(pdf_path)
        if size < 8:  # 连 %PDF- 都放不下
            return False
        with open(pdf_path, 'rb') as f:
            if f.read(5) != b'%PDF-':
                return False
            # %%EOF 之后允许有少量填充/增量更新字节，多留余量避免误判
            tail_len = min(size, 2048)
            f.seek(-tail_len, os.SEEK_END)
            return b'%%EOF' in f.read(tail_len)
    except OSError:
        return False


def get_pdf_page_count(pdf_path):
    """
    使用 pdfinfo 获取 PDF 总页数

    Args:
        pdf_path: PDF 文件路径

    Returns:
        int: 页数；无法获取时返回 None（调用方跳过页数校验）
    """
    try:
        result = subprocess.run(['pdfinfo', pdf_path], capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            match = re.search(r'^Pages:\s+(\d+)', result.stdout, re.MULTILINE)
            if match:
                return int(match.group(1))
    except (FileNotFoundError, subprocess.TimeoutExpired, ValueError) as e:
        logger.warning(f"获取 PDF 页数失败：{e}")
    return None


def remove_partial_file(path):
    """
    删除转换失败/超时后残留的不完整文件

    只删除被 is_valid_pdf 判定为不完整的文件：转换失败不代表目标路径上一定
    是半截产物，也可能是上一次成功转换留下的完好预览，误删会白白丢数据。
    加了这层判断后，各失败分支可以无条件调用本函数。

    Args:
        path: 待删除的文件路径（为 None 或空时直接返回）
    """
    if not path:
        return
    try:
        if os.path.exists(path) and not is_valid_pdf(path):
            os.remove(path)
            logger.warning(f"已清理转换残留的不完整文件：{path}")
    except OSError as e:
        logger.warning(f"清理残留文件失败：{path} ({e})")


def remove_partial_images(output_prefix):
    """
    删除 pdftoppm 失败/超时后残留的部分页面图片

    pdftoppm 被 kill 时会留下 {prefix}-1.png .. {prefix}-N.png 中的一部分，
    这些文件名与正常产物完全一致，会被 get_preview_images() 的 glob 一并收进
    预览，导致预览显示残缺页面。

    Args:
        output_prefix: pdftoppm 输出前缀（不含页码和扩展名）
    """
    if not output_prefix:
        return
    pattern = f"{glob.escape(output_prefix)}-*.png"
    for img_path in glob.glob(pattern):
        try:
            os.remove(img_path)
            logger.warning(f"已清理转换残留的不完整预览图：{img_path}")
        except OSError as e:
            logger.warning(f"清理残留预览图失败：{img_path} ({e})")


def convert_pdf_to_images(pdf_path, output_dir, dpi=150, pdf_filename=None):
    """
    Convert PDF pages to PNG images using pdftoppm

    Args:
        pdf_path: Input PDF file path
        output_dir: Output directory
        dpi: Resolution in dots per inch (default 150)
        pdf_filename: PDF filename (e.g., "document.pdf")

    Returns:
        List of generated image paths, or empty list if failed
    """
    # 预先置空：subprocess 超时可能发生在 output_prefix 赋值之前，
    # 异常分支里需要这个变量做残留清理，不能让它未定义。
    output_prefix = None
    try:
        # Check if pdftoppm is available
        try:
            subprocess.run(['pdftoppm', '-h'], capture_output=True, timeout=5)
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            logger.error("pdftoppm not available (install poppler-utils)")
            return []

        # Generate output filename prefix (same as PDF name without .pdf extension)
        # Use provided filename (keeps timestamp) if available
        if pdf_filename:
            # Remove .pdf extension if present
            if pdf_filename.lower().endswith('.pdf'):
                pdf_name = os.path.splitext(pdf_filename)[0]
            else:
                pdf_name = pdf_filename
        else:
            # Extract from pdf_path
            pdf_name = os.path.splitext(os.path.basename(pdf_path))[0]
        
        output_prefix = os.path.join(output_dir, pdf_name)

        # Convert PDF to PNG images
        # -png: output format
        # -r: resolution in DPI
        # Output files will be: {prefix}-1.png, {prefix}-2.png, ...
        cmd = ['pdftoppm', '-png', '-r', str(dpi), pdf_path, output_prefix]

        logger.info(f"Converting PDF to images: {' '.join(cmd)}")
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)

        if result.returncode == 0:
            # Find all generated images using glob
            # pdftoppm generates files like: prefix-1.png, prefix-2.png, ...
            image_pattern = f"{glob.escape(output_prefix)}-*.png"
            image_files = sorted(glob.glob(image_pattern))

            logger.info(f"Generated {len(image_files)} page images")
            return image_files

        logger.error(f"PDF to image conversion failed: {result.stderr}")
        # 非零退出时 pdftoppm 可能已写出部分页面。残留的 {prefix}-N.png 与正常
        # 产物命名完全一致，会被 get_preview_images() 的 glob 收进预览，
        # 展示出残缺页面，必须就地清理。
        remove_partial_images(output_prefix)
        return []

    except subprocess.TimeoutExpired:
        logger.error("PDF to image conversion timeout")
        # 超时被 kill 时已写出的页面是截断的，清理掉
        remove_partial_images(output_prefix)
        return []
    except Exception as e:
        logger.error(f"PDF to image conversion failed: {e}")
        remove_partial_images(output_prefix)
        return []



def get_preview_images(pdf_filename):
    """
    Get list of preview images for a PDF file
    
    Args:
        pdf_filename: PDF filename (e.g., "document.pdf")
    
    Returns:
        List of dicts with page number and image path
    """
    try:
        
        # Get the base name without extension
        if pdf_filename.lower().endswith('.pdf'):
            base_name = pdf_filename[:-4]
        else:
            base_name = pdf_filename
        
        # Image files are named: {base_name}-1.png, {base_name}-2.png, ...
        image_pattern = os.path.join(app.config['PREVIEW_FOLDER'], f"{glob.escape(base_name)}-*.png")
        image_files = sorted(glob.glob(image_pattern))
        
        # Extract page numbers from filenames
        images = []
        for img_path in image_files:
            img_filename = os.path.basename(img_path)
            # Extract page number from filename like "document-1.png"
            m = re.search(r'-(\d+)\.png$', img_filename)
            if m:
                page_num = int(m.group(1))
                images.append({
                    'page': page_num,
                    'filename': img_filename
                    # Removed 'path' for security - frontend uses /api/preview/ endpoint
                })
        
        return images
    
    except Exception as e:
        logger.error(f"Failed to get preview images: {e}")
        return []


def convert_to_pdf(input_file, output_dir):
    """
    使用 LibreOffice 将文档转换为 PDF

    Args:
        input_file: 输入文件路径
        output_dir: 输出目录

    Returns:
        转换后的 PDF 文件路径，如果失败返回 None
    """
    # 预先算出输出路径：超时被 kill 或抛异常时，except 分支必须用它定位并删除
    # 已写出一半的 PDF。原先 pdf_path 在 subprocess.run 之后才赋值，
    # 导致 except 分支拿不到它，残留文件留在 previews/ 里。
    filename = os.path.basename(input_file)
    name, ext = os.path.splitext(filename)
    pdf_path = os.path.join(output_dir, f"{name}.pdf")

    try:
        # 检查 libreoffice 是否可用
        try:
            subprocess.run(['libreoffice', '--version'],
                         capture_output=True, timeout=5)
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            logger.error("LibreOffice 未安装或不可用")
            # 此处直接 return 会绕过外层的失败清理。输出路径上若残留着上一次
            # 被 kill 留下的半截 PDF，不清理就会一直被后续打印流程误用。
            # 函数只删不完整的文件，此处调用不会误伤完好的预览。
            remove_partial_file(pdf_path)
            return None

        # 使用 libreoffice 转换
        cmd = [
            'libreoffice',
            '--headless',
            '--convert-to', 'pdf',
            '--outdir', output_dir,
            input_file
        ]

        logger.info(f"开始转换文档：{filename}")
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)

        # LibreOffice 可能返回非零退出码但实际转换成功，所以仍以文件为准；
        # 但只检查 exists 会把被 kill 后截断的 PDF 当成成功，必须校验完整性
        if is_valid_pdf(pdf_path):
            logger.info(f"文档转换成功：{pdf_path}")
            # 注意：图片预览由 api_upload() 统一生成，避免重复调用
            return pdf_path

        # 转换失败，记录详细错误
        error_msg = result.stderr.strip() if result.stderr else "未知错误"
        logger.error(f"文档转换失败：{error_msg}")
        logger.error(f"PDF 文件不存在或不完整：{pdf_path}")
        # 可能残留半截 PDF，删掉，避免后续被 get_printable_file 当成可打印文件
        remove_partial_file(pdf_path)
        return None

    except subprocess.TimeoutExpired:
        logger.error("文档转换超时")
        remove_partial_file(pdf_path)
        return None
    except Exception as e:
        logger.error(f"文档转换异常：{e}")
        remove_partial_file(pdf_path)
        return None

def convert_image_to_pdf(input_file, output_dir):
    """
    将图片转换为 PDF
    - raster 图片（jpg/jpeg/png/gif/bmp）：使用 img2pdf（无损），不可用时降级 LibreOffice
    - SVG：使用 LibreOffice 转换

    Args:
        input_file: 输入图片路径
        output_dir: 输出目录

    Returns:
        转换后的 PDF 文件路径，如果失败返回 None
    """
    filename = os.path.basename(input_file)
    name, ext = os.path.splitext(filename)
    ext_lower = ext.lower()
    pdf_filename = f"{name}.pdf"
    pdf_path = os.path.join(output_dir, pdf_filename)

    # SVG：img2pdf 不支持，直接用 LibreOffice
    if ext_lower == '.svg':
        logger.info(f"SVG 文件使用 LibreOffice 转换：{filename}")
        return convert_to_pdf(input_file, output_dir)

    # raster 图片：优先使用 img2pdf（无损）
    if IMG2PDF_AVAILABLE:
        try:
            with open(input_file, 'rb') as f:
                pdf_bytes = img2pdf.convert(f.read())
            with open(pdf_path, 'wb') as f:
                f.write(pdf_bytes)
            # exists 不足以判定成功：写入中途失败（磁盘满等）会留下截断文件，
            # 后续 get_printable_file 会把它当成可打印文件送去打印机
            if is_valid_pdf(pdf_path):
                logger.info(f"图片转换成功（img2pdf）：{pdf_path}")
                return pdf_path
            logger.error(f"图片转换失败（img2pdf），输出不存在或不完整：{pdf_path}")
            remove_partial_file(pdf_path)
        except Exception as e:
            logger.warning(f"img2pdf 转换失败（{e}），降级到 LibreOffice")
            # 写入中途抛异常会留下半截 PDF，清掉后再走 fallback，
            # 否则 LibreOffice 也失败时残留文件会被后续流程误用
            remove_partial_file(pdf_path)

    # fallback：使用 LibreOffice
    logger.info(f"使用 LibreOffice 转换图片：{filename}")
    return convert_to_pdf(input_file, output_dir)

def get_preview_file(original_filename):
    """
    获取预览文件路径

    Args:
        original_filename: 原始文件名

    Returns:
        预览文件路径（PDF），如果无法预览返回 None

    注意：PDF 复制和文档转换应在 api_upload() 中完成，这里只返回已存在的路径
    """
    # 安全检查：只获取文件名，移除路径部分
    original_filename = os.path.basename(original_filename)

    # 统一逻辑：所有文件类型都返回 previews/目录中对应的 PDF
    # 如果是 PDF，直接返回 previews/目录的 PDF
    if original_filename.lower().endswith('.pdf'):
        pdf_path = get_safe_path(app.config['PREVIEW_FOLDER'], original_filename)
        if pdf_path and is_valid_pdf(pdf_path):
            return pdf_path
        return None

    # 图片和文档：返回 previews/目录的 {basename}.pdf
    if is_image_file(original_filename) or is_document_file(original_filename):
        pdf_filename = os.path.splitext(original_filename)[0] + '.pdf'
        pdf_path = get_safe_path(app.config['PREVIEW_FOLDER'], pdf_filename)
        if pdf_path and is_valid_pdf(pdf_path):
            return pdf_path
        return None

    return None



def get_printers_fast():
    """获取可用的 CUPS 打印机列表（不做 IPP 在线探测）"""
    try:
        result = _lpstat(['-p'])
        printers = []
        if result.returncode == 0:
            lines_output = result.stdout.strip().split('\n')
            for line in lines_output:
                # 检测包含"printer"关键字的行
                if 'printer' in line.lower():
                    # 提取打印机名称
                    parts = line.split()
                    if len(parts) >= 2 and parts[0].lower() == 'printer':
                        printer_name = parts[1]
                        # 提取状态
                        status = _parse_printer_state(line)

                        # 获取打印机 URI
                        printer_uri = get_printer_uri(printer_name)

                        # 快速版本：不进行在线探测，初始状态为 unknown
                        printers.append({
                            'name': printer_name,
                            'status': status,
                            'uri': printer_uri,
                            'online_status': 'unknown'
                        })

        if not printers:
            logger.warning("未检测到可用打印机")

        return printers
    except Exception as e:
        logger.error(f"获取打印机列表失败：{e}")
        return []





def extract_pdf_pages_to_tmp(input_pdf, page_range):
    """
    使用 pdftk 提取 PDF 指定页面到 /tmp 目录（系统重启后自动清除）

    Args:
        input_pdf: 输入 PDF 路径
        page_range: 页面范围，如 "1-5 8 10-12"（空格分隔，不支持逗号）

    Returns:
        (pdf_path, error_message) 元组
    """
    # 预先置空：异常分支要拿它清理残留的半截 PDF，不能未定义
    output_pdf = None
    try:
        # 生成输出文件名到/tmp 目录
        base_name = os.path.splitext(os.path.basename(input_pdf))[0]
        unique_id = uuid.uuid4().hex[:8]
        output_pdf = os.path.join('/tmp', f"print_{base_name}_{unique_id}_pages_{page_range.replace('-', '_').replace(',', '_').replace(' ', '_')}.pdf")

        # 提前校验页码上限，避免 pdftk 因越界页码报错导致整个打印任务失败
        total_pages = get_pdf_page_count(input_pdf)
        if total_pages:
            requested_max = 0
            for token in page_range.split():
                for num in token.split('-'):
                    requested_max = max(requested_max, int(num))
            if requested_max > total_pages:
                return None, msg('error.page_out_of_range', total=total_pages, requested=requested_max)

        # 检查 pdftk 是否可用
        try:
            result = subprocess.run(['pdftk', '--version'], capture_output=True, text=True, timeout=5)
            logger.info(f"pdftk 版本：{result.stdout.strip()[:100] if result.stdout else 'available'}")
        except FileNotFoundError:
            logger.error("pdftk 未安装")
            return None, msg('error.pdftk_missing')
        except subprocess.TimeoutExpired:
            return None, msg('error.pdftk_timeout')

        # 使用 pdftk 提取页面到/tmp
        # pdftk 需要空格分隔的参数，如：pdftk input.pdf cat 2 4 output out.pdf
        # 将 page_range 按空格分割成多个参数
        page_parts = page_range.split()
        cmd = ['pdftk', input_pdf, 'cat'] + page_parts + ['output', output_pdf]
        logger.info(f"提取 PDF 页面到/tmp: {cmd}")

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)

        # 退出码为 0 仍可能是被 kill 后的截断输出，校验完整性后再返回
        if result.returncode == 0 and is_valid_pdf(output_pdf):
            logger.info(f"PDF 页面提取成功：{output_pdf}")
            return output_pdf, None

        # stderr 受 LC_ALL=C 影响是英文，兜底也用英文，避免英文界面出现中文细节
        error_msg = result.stderr.strip() or 'unknown error'
        logger.error(f"PDF 页面提取失败：{error_msg}")
        # 清掉可能残留的半截文件，避免它一直占着 /tmp
        remove_partial_file(output_pdf)
        return None, msg('error.pdf_extract_failed', detail=error_msg)

    except subprocess.TimeoutExpired:
        logger.error("PDF 页面提取超时")
        # 超时被 kill 时 pdftk 可能已写出部分页面
        remove_partial_file(output_pdf)
        return None, msg('error.pdf_extract_timeout')
    except Exception as e:
        logger.error(f"PDF 页面提取异常：{e}")
        remove_partial_file(output_pdf)
        return None, msg('error.pdf_extract_exception', detail=str(e))


def get_printable_file(filepath, filename, page_range=None):
    """
    获取可打印的文件路径
    - PDF 和图片：返回 previews/或 uploads/目录的文件路径
    - Office 文档：返回 previews/目录的预览 PDF（如不存在则返回错误）
    - 如指定页面范围，生成对应页面的临时 PDF 到/tmp 目录（系统重启后自动清除）

    注意：PDF 复制和文档转换应在 api_upload() 中完成，如文件不存在请重新上传

    Args:
        filepath: 原始文件路径
        filename: 文件名
        page_range: 页面范围，如 "1-5 8 10-12"（空格分隔，不支持逗号）

    Returns:
        (printable_path, error_message, is_temp_file) 元组
        成功返回 (文件路径，None, 是否临时文件)，失败返回 (None, 错误信息，False)
    """
    # 所有文件类型统一路径：在 previews/ 目录找 {base_name}.pdf
    base_name = os.path.splitext(filename)[0]
    pdf_filename = f"{base_name}.pdf"
    pdf_path = get_safe_path(app.config['PREVIEW_FOLDER'], pdf_filename)

    if not pdf_path:
        logger.error(f"预览文件路径不安全：{pdf_filename}")
        return None, msg('error.preview_path_invalid', filename=pdf_filename), False
    if not os.path.exists(pdf_path):
        logger.error(f"预览 PDF 不存在：{pdf_filename}，请重新上传")
        return None, msg('error.preview_missing', filename=pdf_filename), False

    # 纵深防御：转换进程被 kill 或写入中断时，previews/ 里可能残留只写了一半的
    # PDF。仅凭 exists 无法识别，直接送去 lp 会打出损坏文档。这里再校验一次结构
    # 完整性，不合格就要求重新上传（api_upload 会据此覆盖掉损坏的预览文件）。
    if not is_valid_pdf(pdf_path):
        logger.error(f"预览 PDF 不完整（可能转换被中断）：{pdf_filename}，请重新上传")
        return None, msg('error.preview_incomplete', filename=pdf_filename), False

    logger.info(f"使用预览 PDF: {pdf_path}")
    if page_range and page_range.strip():
        logger.info(f"从预览 PDF 提取页面范围：{page_range}")
        extracted_pdf, error = extract_pdf_pages_to_tmp(pdf_path, page_range.strip())
        if extracted_pdf:
            return extracted_pdf, None, True
        return None, error, False
    return pdf_path, None, False


def submit_print_job(filepath, printer_name, color_mode='mono', duplex='two-sided-long-edge', orientation='portrait', paper_size='A4', paper_type='plain', copies=1, page_range=None, mirror=False, print_scaling='auto-fit'):
    """
    提交打印任务到CUPS

    Args:
        filepath: 文件路径
        printer_name: 打印机名称
        color_mode: color/mono
        duplex: one-sided/two-sided-long-edge/two-sided-short-edge
        orientation: portrait/landscape (打印方向)
        paper_size: 纸张大小 (auto, A4, A3, A2, A1, A5, A6, B4, B5, 3.5x5, 4x6, 5x7, 8x10, Letter, Legal, Executive, Tabloid)
        paper_type: 纸张材质 (plain, photo, glossy, matte, transparency, envelope, cardstock, labels, auto)
        copies: 打印份数
        page_range: 页面范围，格式如 "1-5 8 10-12"（空格分隔，不支持逗号）
        mirror: 是否镜像打印
        print_scaling: 打印缩放 (none, fill, fit, auto-fit, auto)
    """
    job_id = str(uuid.uuid4())
    filename = os.path.basename(filepath)
    # 先初始化，保证异常记录里也能引用（get_printable_file 本身抛异常时不会未定义）
    actual_print_file = None
    try:
        # 所有文件类型（文档、图片、PDF）均有对应的预览 PDF
        actual_print_file, conversion_error, _ = get_printable_file(filepath, filename, page_range)
        
        if conversion_error:
            logger.error(f"文件转换失败：{conversion_error.code} {conversion_error.params}")
            with print_jobs_lock:
                print_jobs[job_id] = {
                    'id': job_id,
                    'filename': filename,
                    'printer': printer_name,
                    'status': 'failed',
                    'message_code': conversion_error.code,
                    'message_params': conversion_error.params,
                    'timestamp': datetime.now().isoformat(),
                    'progress': 0
                }
            return job_id, False
        
        # 构建lp命令
        cmd = ['lp', '-d', printer_name, '-n', str(copies)]

        # 添加纸张大小设置
        # PWG 5101.1 标准纸张大小映射（多品牌打印机兼容）
        # 参考：https://www.pwg.org/standards.html
        # 格式说明：iso_* = ISO 标准，na_* = 北美标准，jpn_* = 日本标准，om_* = 其他标准
        paper_size_map = {
            # ISO 标准纸张 (A 系列)
            'A4': 'iso_a4_210x297mm',    # A4 (210×297mm)
            'A3': 'iso_a3_297x420mm',    # A3 (297×420mm)
            'A2': 'iso_a2_420x594mm',    # A2 (420×594mm)
            'A1': 'iso_a1_594x841mm',    # A1 (594×841mm)
            'A5': 'iso_a5_148x210mm',    # A5 (148×210mm)
            'A6': 'iso_a6_105x148mm',    # A6 (105×148mm)

            # ISO 标准纸张 (B 系列)
            'B4': 'iso_b4_250x353mm',    # B4 (250×353mm)
            'B5': 'iso_b5_176x250mm',    # B5 (176×250mm)

            # 照片纸尺寸 (英寸)
            '3.5x5': 'na_index-3.5x5_3.5x5in',       # 3.5×5 英寸照片
            '4x6': 'na_index-4x6_4x6in',         # 4×6 英寸照片 (102×152mm)
            '5x7': 'na_5x7_5x7in',               # 5×7 英寸照片 (127×178mm)
            '8x10': 'na_8x10_8x10in',              # 8×10 英寸照片 (203×254mm)

            # 北美常用尺寸
            'Letter': 'na_letter_8.5x11in',        # Letter (8.5×11 英寸)
            'Legal': 'na_legal_8.5x14in',          # Legal (8.5×14 英寸)
            'Executive': 'na_executive_7.25x10.5in',  # Executive (7.25×10.5 英寸)
            'Tabloid': 'na_ledger_11x17in',        # 11×17 英寸 (Tabloid/Ledger)

        }
        # 纸张大小为 auto 时不传 media，交由打印机默认纸张处理，避免与打印机能力冲突
        if paper_size != 'auto':
            cups_paper_size = paper_size_map.get(paper_size, 'iso_a4_210x297mm')
            cmd.extend(['-o', f'media={cups_paper_size}'])

        # 添加纸张材质设置
        # PWG 5101.1 标准介质类型映射（多品牌打印机兼容）
        paper_type_map = {
            # 标准类型 (PWG 5101.1)
            'plain': 'stationery',       # 普通纸
            'paper': 'stationery',       # 普通纸别名
            'normal': 'stationery',      # 普通纸别名
            'photo': 'photographic',     # 照片纸
            'glossy': 'photographic-glossy',  # 光面照片纸
            'matte': 'photographic-matte',    # 哑光照片纸
            'transparency': 'transparency',   # 透明胶片（幻灯片）
            'envelope': 'envelope',      # 信封
            'labels': 'labels',          # 标签纸
            'cardstock': 'cardstock',    # 卡片纸
        }
        # 自动选择时不传 media-type，交由打印机决定
        if paper_type != 'auto':
            cups_paper_type = paper_type_map.get(paper_type.lower(), 'stationery')
            cmd.extend(['-o', f'media-type={cups_paper_type}'])

        # 添加色彩设置
        if color_mode == 'mono':
            cmd.extend(['-o', 'print-color-mode=monochrome'])
        else:
            cmd.extend(['-o', 'print-color-mode=color'])
            
        # 添加双面打印设置
        if duplex == 'two-sided-long-edge':
            cmd.extend(['-o', 'sides=two-sided-long-edge'])
        elif duplex == 'two-sided-short-edge':
            cmd.extend(['-o', 'sides=two-sided-short-edge'])
        else:
            cmd.extend(['-o', 'sides=one-sided'])

        # 添加打印方向设置（纵向/横向）
        if orientation == 'landscape':
            cmd.extend(['-o', 'orientation-requested=4'])
        else:
            cmd.extend(['-o', 'orientation-requested=3'])

        # 页面范围已在文件处理时处理，不需要再传递给 CUPS
        # 注意：打印机可能不支持 page-ranges 属性，所以我们在文件层面处理
        
        # 添加打印缩放设置
        if print_scaling and print_scaling.strip():
            cmd.extend(['-o', f'print-scaling={print_scaling.strip()}'])

        # 添加镜像打印设置（水平翻转）
        if mirror:
            cmd.extend(['-o', 'mirror'])
        
        # 添加文件
        cmd.append(actual_print_file)
        
        # 记录打印命令（用于调试）
        logger.info(f"执行打印命令: {' '.join(cmd)}")
        logger.info(f"打印参数: color_mode={color_mode}, duplex={duplex}, orientation={orientation}, paper_size={paper_size}, paper_type={paper_type}, copies={copies}, page_range={page_range}")

        # 记录队列是否具备“出纸完成后再结束任务”的前提：
        # ipp:// 且未关闭 waitjob 时，CUPS 的 IPP backend 会等待打印机终态。
        # 其他连接方式（usb/socket/lpd）只能确认数据已发送，完成文案需降级。
        completion_confirmed = is_ipp_waitjob_enabled(printer_name)
        if not completion_confirmed:
            logger.warning(f"打印机 {printer_name} 不是 ipp:// 队列或 waitjob 已关闭，无法确认出纸完成")

        # 执行打印命令（强制 LC_ALL=C，确保 "request id is ..." 解析稳定，避免非英文 locale 下提取不到 CUPS 任务 ID）
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=30,
            env={**os.environ, 'LC_ALL': 'C'}
        )

        # 提取CUPS任务ID，格式通常是 "request id is PDF_Printer-1 (1 file(s))"
        cups_job_id = None
        if result.returncode == 0:
            match = re.search(r'request id is .+-(\d+)', result.stdout, re.IGNORECASE)
            if match:
                cups_job_id = match.group(1)
            else:
                logger.warning(f"lp 输出中未找到任务 ID：{result.stdout.strip()}")

        # 更新任务状态
        if result.returncode == 0:
            job_status = 'submitted' if cups_job_id else 'unknown'
            job_message = msg('job.submitted') if cups_job_id else msg('job.no_job_id_submitted')
        else:
            job_status = 'failed'
            stderr_text = result.stderr.strip()
            job_message = (
                msg('job.submit_failed', detail=stderr_text)
                if stderr_text else msg('job.submit_failed_no_detail')
            )

        with print_jobs_lock:
            print_jobs[job_id] = {
                'id': job_id,
                'cups_job_id': cups_job_id,
                'filename': os.path.basename(filepath),
                'printer': printer_name,
                'color_mode': color_mode,
                'duplex': duplex,
                'orientation': orientation,
                'paper_size': paper_size,
                'paper_type': paper_type,
                'copies': copies,
                'page_range': page_range,
                'print_scaling': print_scaling,
                'mirror': mirror,
                'completion_confirmed': completion_confirmed,
                'actual_print_file': actual_print_file,
                'status': job_status,
                'message_code': job_message.code,
                'message_params': job_message.params,
                'timestamp': datetime.now().isoformat(),
                'progress': 0
            }

        if result.returncode == 0 and cups_job_id:
            # 启动后台线程监控进度
            logger.info(f"启动监控线程：job_id={job_id}, cups_job_id={cups_job_id}, printer_name={printer_name}")
            monitor_thread = threading.Thread(
                target=monitor_job_progress,
                args=(job_id, cups_job_id, printer_name)
            )
            monitor_thread.daemon = True
            monitor_thread.start()

        return job_id, result.returncode == 0

    except Exception as e:
        with print_jobs_lock:
            print_jobs[job_id] = {
                'id': job_id,
                'filename': os.path.basename(filepath),
                'printer': printer_name,
                'status': 'error',
                'message_code': 'job.error',
                'message_params': {'detail': str(e)},
                # 记录实际打印文件，异常时也能在用户删除任务记录时清掉 /tmp 抽取页 PDF
                'actual_print_file': actual_print_file,
                'timestamp': datetime.now().isoformat(),
                'progress': 0
            }
        return job_id, False

# job-state 是 CUPS 维护的权威状态，跨版本稳定：
# CUPS 2.2.7 ~ 2.4.7 在任务完成/取消/中止时会把 job-state-reasons 统一覆盖成
# processing-to-stop-point，因此不能用 reasons 字符串判定终态；2.4.8 起才修复。
# 只有这三个是离开活动队列的终态；processing-stopped 在队列内仍应显示“已停止”。
_JOB_STATE_TO_FINAL = {
    'completed': 'completed',
    'canceled': 'cancelled',
    'aborted': 'failed',
}

# 对用户没有信息量的 job-state-reasons，展示前过滤掉
_UNINFORMATIVE_REASONS = {'none', 'processing-to-stop-point'}

_job_state_unavailable_logged = False


def _displayable_reason(reasons):
    """过滤无意义的 job-state-reasons，避免把 processing-to-stop-point 展示给用户。"""
    if not reasons:
        return ''
    tokens = [r.strip() for r in reasons.split(',')]
    tokens = [r for r in tokens if r and r not in _UNINFORMATIVE_REASONS]
    return ', '.join(tokens)


def _query_job_state(printer_name, cups_job_id, timeout=5):
    """
    通过本地 CUPS 的 IPP 接口读取该任务的 job-state。

    使用 ipptool 而不是解析 lpstat：lpstat 不输出 job-state 数值，而
    job-state-reasons 在旧版 CUPS 上会被统一覆盖，无法区分终态。

    Returns:
        (state, reasons)，state 为小写状态名（completed / canceled / aborted /
        pending-held / processing 等）；查询失败返回 (None, '')。
    """
    global _job_state_unavailable_logged

    test_content = f"""{{
    NAME "Get-Job-State"
    OPERATION Get-Job-Attributes
    GROUP operation
    ATTR charset attributes-charset utf-8
    ATTR language attributes-natural-language en
    ATTR uri printer-uri ipp://localhost/printers/{printer_name}
    ATTR integer job-id {int(cups_job_id)}
    ATTR keyword requested-attributes job-state,job-state-reasons
}}
"""
    test_file = None
    try:
        fd, test_file = tempfile.mkstemp(suffix='.test')
        os.write(fd, test_content.encode('utf-8'))
        os.close(fd)
        result = subprocess.run(
            ['ipptool', '-tv', f'ipp://localhost/printers/{printer_name}', test_file],
            capture_output=True, text=True, timeout=timeout,
            env={**os.environ, 'LC_ALL': 'C'}
        )
        output = result.stdout or ''
    except FileNotFoundError:
        if not _job_state_unavailable_logged:
            logger.error("ipptool 不可用（需要 cups-ipp-utils），无法查询 job-state")
            _job_state_unavailable_logged = True
        return None, ''
    except subprocess.TimeoutExpired:
        logger.warning(f"查询任务 {cups_job_id} 的 job-state 超时")
        return None, ''
    except Exception as e:
        logger.warning(f"查询任务 {cups_job_id} 的 job-state 失败：{e}")
        return None, ''
    finally:
        if test_file:
            try:
                os.unlink(test_file)
            except OSError:
                pass

    # ipptool 即使 IPP 返回 not-found 也可能退出码为 0，必须看 status-code
    if 'status-code = successful-ok' not in output:
        return None, ''
    match = re.search(r'^\s*job-state \(enum\)\s*=\s*(\S+)', output, re.MULTILINE)
    if not match:
        return None, ''
    state = match.group(1).strip().lower()
    reasons_match = re.search(
        r'^\s*job-state-reasons \((?:keyword|1setOf keyword)\)\s*=\s*(.*)$',
        output, re.MULTILINE
    )
    reasons = reasons_match.group(1).strip().lower() if reasons_match else ''
    return state, reasons


# 打印机能力缓存：只缓存“确认支持”的结果，避免临时查询失败被长期记住
_printer_caps_cache = {}  # printer_name -> (过期时间戳, 设备URI)
_printer_caps_lock = threading.Lock()
_PRINTER_CAPS_TTL = 300  # 秒


def _query_operations_supported(uri, timeout=5):
    """查询打印机（设备 URI）的 operations-supported 是否包含 Get-Job-Attributes。"""
    test_content = f"""{{
    NAME "Get-Printer-Operations"
    OPERATION Get-Printer-Attributes
    GROUP operation
    ATTR charset attributes-charset utf-8
    ATTR language attributes-natural-language en
    ATTR uri printer-uri {uri}
    ATTR keyword requested-attributes operations-supported
}}
"""
    test_file = None
    try:
        fd, test_file = tempfile.mkstemp(suffix='.test')
        os.write(fd, test_content.encode('utf-8'))
        os.close(fd)
        result = subprocess.run(
            ['ipptool', '-tv', uri, test_file],
            capture_output=True, text=True, timeout=timeout,
            env={**os.environ, 'LC_ALL': 'C'}
        )
        output = result.stdout or ''
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False
    except Exception as e:
        logger.warning(f"查询打印机能力失败：{e}")
        return False
    finally:
        if test_file:
            try:
                os.unlink(test_file)
            except OSError:
                pass

    if 'status-code = successful-ok' not in output:
        return False
    ops_text = ' '.join(re.findall(
        r'^\s*operations-supported \(1setOf enum\)\s*=\s*(.*)$',
        output, re.MULTILINE
    ))
    if not ops_text:
        return False
    operations = {op.strip().lower() for op in re.split(r'[,\s]+', ops_text) if op.strip()}
    return 'get-job-attributes' in operations


def printer_supports_get_job_attributes(printer_name):
    """
    判断打印机是否声明支持 Get-Job-Attributes。

    CUPS 的 ipp backend 只有在 waitjob=on **且**打印机支持 Get-Job-Attributes
    时才会等待打印机终态；否则数据发完就结束本地任务，不能确认出纸完成。
    """
    uri = get_printer_uri(printer_name)
    if not uri or not re.match(r'^ipps?://', uri, re.IGNORECASE):
        return False

    now = time.time()
    with _printer_caps_lock:
        cached = _printer_caps_cache.get(printer_name)
        if cached and cached[0] > now and cached[1] == uri:
            return True

    supported = _query_operations_supported(uri)
    if supported:
        with _printer_caps_lock:
            _printer_caps_cache[printer_name] = (now + _PRINTER_CAPS_TTL, uri)
    return supported


def get_job_final_state(printer_name, cups_job_id):
    """
    查询 CUPS 任务的最终状态。

    以 job-state 为准（跨 CUPS 版本稳定）。不能用 job-state-reasons：
    CUPS 2.2.7 ~ 2.4.7 会把完成/取消/中止的 reasons 统一覆盖成
    processing-to-stop-point，无法区分三种终态。

    Returns:
        (state, reason)，state 为 'completed' / 'cancelled' / 'failed' / 'unknown'，
        reason 为可展示的 job-state-reasons（已过滤无意义值）。
    """
    state, reasons = _query_job_state(printer_name, cups_job_id)
    final_state = _JOB_STATE_TO_FINAL.get(state or '')
    if final_state:
        return final_state, _displayable_reason(reasons)
    return 'unknown', _displayable_reason(reasons)


def _active_job_state(block_lines):
    """从 lpstat -l 的任务属性块判断是否被 hold / stopped。

    只看 Status:/Alerts: 行：属性块里还有 "File: xxx.pdf"，
    若扫描整块文本，文件名含 stop/hold/pause（如 stop-sign.pdf）会被误判。
    """
    reasons = []
    for line in block_lines[1:]:
        s = line.strip()
        if s.lower().startswith(('status:', 'alerts:', 'alert:')):
            reasons.append(s.split(':', 1)[1].strip().lower())
    attrs_text = '\n'.join(reasons)
    if 'hold' in attrs_text or 'pause' in attrs_text:
        return 'held'
    if 'stop' in attrs_text:
        return 'stopped'
    return None


def monitor_job_progress(job_id, cups_job_id, printer_name):
    """
    监控打印任务进度（根据队列位置）

    每秒检查任务是否在 CUPS 队列中：
    - 不在队列：连续两次确认后读取该任务的 job-state 判定终态
      （completed/canceled/aborted；不使用随版本变化的 job-state-reasons）
    - 在队列中且为最小 job ID：处于队首，开始处理计时
    - 在队列中但不是最小 job ID：排队等待
    - hold / stopped / pending-held / processing-stopped：提示等待人工处理
    - 超过 10 分钟：继续监控，状态中显示已执行时长
    - 安全上限：2 小时（避免线程永久存活）

    容错：查询失败按 1 秒间隔重试，仅用于覆盖网络丢包等短暂抖动；
    连续 5 次失败说明 CUPS 本身不可用（如 cupsd 重启），标记 error 并退出监控。
    单次查不到任务不算数，需连续两次确认后才会去读取终态；终态查询失败时
    再等待约 12 秒，避免历史尚未落盘就误判为未知。
    """
    start_time = time.time()
    processing_start_time = None
    max_monitor_time = 2 * 60 * 60
    long_job_notice_time = 10 * 60
    max_query_failures = 5
    missing_confirmations = 2
    max_unknown_confirmations = 12
    consecutive_query_failures = 0
    missing_streak = 0
    unknown_streak = 0

    while True:
        with print_jobs_lock:
            if job_id not in print_jobs:
                logger.debug(f"任务 {job_id} 不存在，停止监控")
                break
            job_status = print_jobs[job_id].get('status')

        if job_status == 'cancelled':
            logger.debug(f"任务 {job_id} 已取消，停止监控")
            break

        elapsed_time = time.time() - start_time
        elapsed_minutes = int(elapsed_time // 60)

        if elapsed_time >= max_monitor_time:
            with print_jobs_lock:
                if job_id in print_jobs:
                    print_jobs[job_id]['status'] = 'timeout'
                    print_jobs[job_id]['progress'] = 90
                    print_jobs[job_id].update(_message_fields('job.timeout', minutes=elapsed_minutes))
            logger.warning(f"任务 {job_id} 超过 {int(max_monitor_time/60)} 分钟仍未结束，停止监控")
            break

        try:
            # 用 -l 获取任务属性块，才能识别 hold / stopped，而不是只看“在不在队列”
            queue_result = _lpstat(['-l', '-o', printer_name])

            if queue_result.returncode != 0:
                consecutive_query_failures += 1
                logger.warning(
                    f"查询任务 {job_id} 队列失败（第 {consecutive_query_failures} 次）："
                    f"{queue_result.stderr.strip()}"
                )
                if consecutive_query_failures < max_query_failures:
                    # 短暂抖动（如网络丢包）重试即可
                    time.sleep(1)
                    continue
                # 连续失败说明 CUPS 本身不可用（如 cupsd 重启），不是任务终态。
                # 标记 error 并退出监控，避免误判成 completed/unknown，也避免线程空转。
                with print_jobs_lock:
                    if job_id in print_jobs:
                        print_jobs[job_id]['status'] = 'error'
                        print_jobs[job_id].update(_message_fields('job.query_failed'))
                logger.error(
                    f"任务 {job_id} 连续 {max_query_failures} 次查询队列失败，停止监控"
                )
                break
            consecutive_query_failures = 0

            # 按 job 头行分组：头行形如 "Printer-123 user 1024 ..."，
            # 后续缩进行是该任务的属性（Alerts 等）
            blocks = {}
            current_id = None
            for line in queue_result.stdout.splitlines():
                m = re.match(rf'{re.escape(printer_name)}-(\d+)\s', line)
                if m:
                    current_id = int(m.group(1))
                    blocks[current_id] = [line]
                elif current_id is not None:
                    blocks[current_id].append(line)

            current_cups_id = int(cups_job_id)
            job_in_queue = queue_result.returncode == 0 and current_cups_id in blocks

            final_state = None
            final_reason = ''

            if job_in_queue:
                missing_streak = 0
                unknown_streak = 0

                # job-state 是权威状态；取不到时退回文本判断（兼容 ipptool 不可用）
                ipp_state, ipp_reasons = _query_job_state(printer_name, cups_job_id)
                active_state = ipp_state
                if active_state is None:
                    active_state = _active_job_state(blocks[current_cups_id])

                if ipp_state in _JOB_STATE_TO_FINAL:
                    # 队列快照滞后于终态，以 job-state 为准
                    final_state = _JOB_STATE_TO_FINAL[ipp_state]
                    final_reason = _displayable_reason(ipp_reasons)
                else:
                    # 被 hold / stopped 的任务不参与“队首”判断，避免阻塞后续任务
                    printable_ids = [
                        jid for jid in blocks
                        if jid == current_cups_id or _active_job_state(blocks[jid]) is None
                    ]
                    is_front = printable_ids and current_cups_id == min(printable_ids)

                    if active_state in ('pending-held', 'held'):
                        with print_jobs_lock:
                            if job_id in print_jobs:
                                print_jobs[job_id]['status'] = 'held'
                                print_jobs[job_id].update(_message_fields('job.held'))
                        # 只在状态切换时记录，避免每秒一条日志
                        if job_status != 'held':
                            logger.warning(f"任务 {job_id} 处于 hold 状态，等待人工恢复")
                    elif active_state in ('processing-stopped', 'stopped'):
                        with print_jobs_lock:
                            if job_id in print_jobs:
                                print_jobs[job_id]['status'] = 'stopped'
                                print_jobs[job_id].update(_message_fields('job.stopped'))
                        if job_status != 'stopped':
                            logger.warning(f"任务 {job_id} 处于 stopped 状态，等待人工处理")
                    elif is_front:
                        # 队首：开始或继续处理计时
                        if processing_start_time is None:
                            processing_start_time = time.time()
                        processing_elapsed = time.time() - processing_start_time
                        progress = min(90, int(processing_elapsed))
                        with print_jobs_lock:
                            if job_id in print_jobs:
                                print_jobs[job_id]['status'] = 'processing'
                                print_jobs[job_id]['progress'] = progress
                                if elapsed_time >= long_job_notice_time:
                                    print_jobs[job_id].update(_message_fields('job.processing_long', minutes=elapsed_minutes))
                                else:
                                    print_jobs[job_id].update(_message_fields('job.processing', percent=progress))
                        logger.debug(f"任务 {job_id} 正在打印，进度：{progress}%")
                    else:
                        # 排队中：重置处理计时，显示前方任务数
                        processing_start_time = None
                        sorted_ids = sorted(printable_ids)
                        position = sorted_ids.index(current_cups_id)
                        with print_jobs_lock:
                            if job_id in print_jobs:
                                print_jobs[job_id]['status'] = 'queued'
                                print_jobs[job_id]['progress'] = 0
                                if elapsed_time >= long_job_notice_time:
                                    print_jobs[job_id].update(_message_fields('job.queued_long', position=position, minutes=elapsed_minutes))
                                else:
                                    print_jobs[job_id].update(_message_fields('job.queued', position=position))
                        logger.debug(f"任务 {job_id} 排队中，前方 {position} 个任务")
            else:
                # 单次成功查询里看不到任务不算数，需连续两次确认，避免调度竞态
                if queue_result.returncode == 0:
                    missing_streak += 1
                    if missing_streak < missing_confirmations:
                        time.sleep(1)
                        continue

                # 任务不在活动队列：按 job-state 确认最终状态（完成/取消/中止）
                final_state, final_reason = get_job_final_state(printer_name, cups_job_id)

                # 终态暂时查不到可能是历史尚未落盘或查询失败，连续确认仍未知才定论
                if final_state == 'unknown' and queue_result.returncode == 0:
                    unknown_streak += 1
                    if unknown_streak < max_unknown_confirmations:
                        time.sleep(1)
                        continue

            if final_state:
                if final_state == 'completed':
                    if processing_start_time is None:
                        processing_start_time = start_time
                    total_time = int(time.time() - processing_start_time)
                    with print_jobs_lock:
                        completion_confirmed = (job_id in print_jobs and
                                                print_jobs[job_id].get('completion_confirmed', False))
                    # 基础条件（ipp + waitjob）满足还不够：打印机必须支持
                    # Get-Job-Attributes，否则 ipp backend 不会等待打印机终态，
                    # 数据发完即结束任务，不能确认出纸完成。
                    if completion_confirmed and not printer_supports_get_job_attributes(printer_name):
                        completion_confirmed = False
                        logger.warning(
                            f"打印机 {printer_name} 未声明支持 Get-Job-Attributes，"
                            f"任务 {job_id} 降级为“已发送，出纸未确认”"
                        )
                    with print_jobs_lock:
                        if job_id in print_jobs:
                            # 非 ipp://、waitjob=off 或打印机不支持 Get-Job-Attributes 时，
                            # 只能确认“已发送”，不能确认出纸完成，
                            # 因此用独立的 sent 状态，避免界面显示绿色的“已完成”。
                            print_jobs[job_id]['status'] = 'completed' if completion_confirmed else 'sent'
                            print_jobs[job_id]['progress'] = 100
                            if completion_confirmed:
                                print_jobs[job_id].update(_message_fields('job.completed', seconds=total_time))
                            else:
                                print_jobs[job_id].update(_message_fields('job.sent_unconfirmed', seconds=total_time))
                    logger.info(f"任务 {job_id} 已结束（{'完成' if completion_confirmed else '已发送，出纸未确认'}）")
                    cleanup_temp_file(job_id)
                elif final_state == 'cancelled':
                    with print_jobs_lock:
                        if job_id in print_jobs:
                            print_jobs[job_id]['status'] = 'cancelled'
                            print_jobs[job_id]['progress'] = 0
                            if final_reason:
                                print_jobs[job_id].update(_message_fields('job.cancelled_reason', reason=final_reason))
                            else:
                                print_jobs[job_id].update(_message_fields('job.cancelled'))
                    logger.info(f"任务 {job_id} 已被取消：{final_reason or '无原因'}")
                elif final_state == 'failed':
                    with print_jobs_lock:
                        if job_id in print_jobs:
                            print_jobs[job_id]['status'] = 'failed'
                            print_jobs[job_id]['progress'] = 0
                            if final_reason:
                                print_jobs[job_id].update(_message_fields('job.failed_reason', reason=final_reason))
                            else:
                                print_jobs[job_id].update(_message_fields('job.failed'))
                    logger.warning(f"任务 {job_id} 已中止：{final_reason or '无原因'}")
                else:
                    with print_jobs_lock:
                        if job_id in print_jobs:
                            print_jobs[job_id]['status'] = 'unknown'
                            print_jobs[job_id]['progress'] = 0
                            if final_reason:
                                print_jobs[job_id].update(_message_fields('job.unknown_reason', reason=final_reason))
                            else:
                                print_jobs[job_id].update(_message_fields('job.unknown'))
                    logger.warning(f"任务 {job_id} 状态无法确认（{final_reason or '可能 CUPS 重启或队列被清空'}）")
                break

        except Exception as e:
            logger.error(f"监控任务进度失败：{e}")
            time.sleep(10)
        else:
            time.sleep(1)


def cleanup_temp_file(job_id):
    """
    清理打印任务的临时文件

    只清理 /tmp 目录下的临时文件，previews 目录的文件保留。

    注意：失败/取消/超时等任务不在此清理临时文件，保留它们是为了让用户可以直接重试；
    这些文件会在用户删除对应的上传文件时，由 api_delete_file 中的 glob 逻辑统一清理。
    """
    with print_jobs_lock:
        if job_id not in print_jobs:
            return
        actual_print_file = print_jobs[job_id].get('actual_print_file')
    
    if not actual_print_file:
        return

    # 只清理 /tmp 目录下的临时文件
    if actual_print_file.startswith('/tmp/'):
        try:
            if os.path.exists(actual_print_file):
                os.remove(actual_print_file)
                logger.info(f"已清理临时文件：{actual_print_file}")
        except Exception as e:
            logger.error(f"清理临时文件失败：{e}")


def get_printer_queue(printer_name):
    """获取特定打印机的队列信息"""
    queue = []
    status = "unknown"
    
    try:
        # 使用 -l 获取长格式，其中的 "File:" 行才是真实文件名。
        # 注意：普通 lpstat -o 的输出为 "printer-123 user size 日期 时间"，
        # 其中并没有文件名，不能把日期字段当文件名。
        result = _lpstat(['-l', '-o'])
        if result.returncode == 0 and result.stdout.strip():
            lines = result.stdout.split('\n')
            current = None
            for raw_line in lines:
                if not raw_line.strip():
                    continue
                if not raw_line[0].isspace():
                    # 任务头：printer-123 user size 日期 时间
                    parts = raw_line.split()
                    match = re.match(rf'^{re.escape(printer_name)}-(\d+)$', parts[0])
                    if match:
                        job_id = match.group(1)
                        current = {
                            'job_id': job_id,
                            'user': parts[1] if len(parts) > 1 else '',
                            'size': parts[2] if len(parts) > 2 else '',
                            # lpstat 头行的剩余字段即提交日期时间，例如 "Mon 10 Nov 2025 03:15:00 PM"
                            'submitted': ' '.join(parts[3:]) if len(parts) > 3 else '',
                            # 没有 File: 信息时回退到任务号，避免展示错误内容
                            'filename': f'#{job_id}'
                        }
                        queue.append(current)
                    else:
                        current = None
                elif current is not None:
                    # 任务详情行：File: /path/to/file.pdf
                    field = raw_line.strip()
                    if field.lower().startswith('file:'):
                        value = field.split(':', 1)[1].strip()
                        if value:
                            current['filename'] = os.path.basename(value)
    except Exception as e:
        logger.error(f"获取打印队列失败: {e}")
    
    try:
        # 获取打印机状态
        printer_status = _lpstat(['-p', printer_name])
        if printer_status.returncode == 0:
            status = _parse_printer_state(printer_status.stdout)
        else:
            logger.warning(f"获取打印机状态失败: {printer_status.stderr}")
    except Exception as e:
        logger.error(f"获取打印机状态失败: {e}")
    
    # 总是返回队列信息，即使状态获取失败
    return {
        'printer': printer_name,
        'status': status,
        'queue': queue,
        'queue_length': len(queue)
    }

@app.route('/')
@app.route('/zh')
def index():
    """中文主页（默认）"""
    trigger_update_check()
    return render_template('index.html',
        display_version=DISPLAY_VERSION,
        max_upload_size=app.config['MAX_CONTENT_LENGTH'],
        allowed_extensions=sorted(app.config['ALLOWED_EXTENSIONS']))

@app.route('/en')
def index_en():
    """English Home Page"""
    trigger_update_check()
    return render_template('index_en.html',
        display_version=DISPLAY_VERSION,
        max_upload_size=app.config['MAX_CONTENT_LENGTH'],
        allowed_extensions=sorted(app.config['ALLOWED_EXTENSIONS']))


@app.route('/api/update-check', methods=['GET'])
def api_update_check():
    """
    获取更新检查结果（供前端轮询）。

    前端在 status=error 时静默处理、不展示错误提示；error 字段仅用于
    调试与外部调用排查（按 X-Lang 渲染）。
    """
    lang = get_request_lang()
    with update_check_lock:
        status = update_check['status']
        latest = update_check['latest']
        checked_at = update_check['checked_at']
        error_code = update_check['error_code']
    response = jsonify({
        'status': status,
        'local_version': APP_VERSION,
        'latest_version': latest,
        'error': t(error_code, lang=lang) if error_code else None,
        'checked_at': checked_at,
    })
    # 前端每 2 秒轮询，必须禁用缓存，避免读到旧结果
    response.headers['Cache-Control'] = 'no-store'
    return response

@app.route('/api/printers', methods=['GET'])
def api_printers():
    """获取可用打印机列表（仅本地枚举，不做在线探测；在线状态请调用 /api/printer/<name>/status）"""
    # 快速模式（不进行在线探测），避免同步逐台探测阻塞请求
    printers = get_printers_fast()

    return jsonify({'printers': printers})


@app.route('/api/printer/<printer_name>/status', methods=['GET'])
def api_printer_status(printer_name):
    """获取单台打印机的在线状态（快速探测）"""
    try:
        # 获取单台打印机信息
        printer = get_single_printer_status(printer_name, timeout=5)
        if not printer:
            return _api_error('error.printer_not_found', 404)
        
        return jsonify({
            'name': printer['name'],
            'status': printer['status'],
            'online_status': printer['online_status'],
            'uri': printer.get('uri')
        })
    except Exception as e:
        logger.error(f"获取打印机 {printer_name} 状态失败：{e}")
        return jsonify({
            'name': printer_name,
            'status': 'unknown',
            'online_status': 'unknown',
            'error': t('error.printer_status_failed', get_request_lang(), detail=str(e)),
            'error_code': 'error.printer_status_failed'
        }), 500


@app.route('/api/printer/<printer_name>', methods=['GET'])
def api_printer_detail(printer_name):
    """获取单台打印机详细信息（墨盒、纸盒、队列信息）"""
    lang = get_request_lang()
    printer_data = {
        'name': printer_name,
        'status': 'unknown',
        'uri': None,
        'ink_cartridges': [],
        'trays': [],
        'queue': [],
        'ipp_status': None,
        'source': 'unknown'
    }

    # 获取打印机基本信息
    try:
        result = _lpstat(['-p', printer_name, '-v'])

        for line in result.stdout.split('\n'):
            match = re.search(r'device\s+for\s+' + re.escape(printer_name) + r':\s*(\S+)', line)
            if match:
                printer_uri = match.group(1).strip()
                printer_data['uri'] = printer_uri

                # 判断打印机类型
                if printer_uri.startswith('ipp') or printer_uri.startswith('http') or printer_uri.startswith('ipps'):
                    # IPP 网络打印机，使用 ipptool 一次性获取所有信息（方案 B：只获取必要的 17 个属性）
                    printer_data['status'] = 'idle'
                    if IPPTOOL_AVAILABLE:
                        try:
                            from ipp_client import get_all_printer_info_with_status
                            all_info = get_all_printer_info_with_status(printer_uri)
                            printer_data['ink_cartridges'] = all_info.get('ink_cartridges', [])
                            printer_data['trays'] = all_info.get('trays', [])
                            printer_data['printer_info'] = all_info.get('printer_info', {})
                            printer_data['ipp_status'] = all_info.get('ipp_status', {})
                            if all_info.get('error'):
                                printer_data['source'] = t('source.ipptool_failed', lang, detail=all_info.get('error'))
                            else:
                                printer_data['source'] = t('source.ipptool', lang, uri=printer_uri)
                        except Exception as e:
                            logger.error(f"通过 ipptool 获取打印机信息失败：{e}")
                            printer_data['source'] = t('source.ipptool_failed_short', lang)
                    else:
                        printer_data['source'] = t('source.ipptool_unavailable', lang)
                else:
                    printer_data['status'] = 'idle'
                    printer_data['source'] = t('source.unsupported', lang)
                break
    except Exception as e:
        logger.error(f"获取打印机信息失败：{e}")
    
    # 获取打印队列
    queue_info = get_printer_queue(printer_name)

    # 打印过程中打印机断电/重启会导致 CUPS 停用队列：设备重新在线后队列仍保持禁用，
    # 表现为页面显示“已禁用”、新任务只排队不打印。检测到在线但队列被停用时自动恢复。
    if queue_info.get('status') in ('disabled', 'stopped'):
        printer_uri = printer_data.get('uri')
        is_online = False
        # 先查冷却再探测：队列持续停用时避免每轮轮询都执行最长数秒的在线探测
        if printer_uri and check_printer_online and not _recover_cooldown_active(printer_name):
            try:
                is_online = bool(check_printer_online(printer_uri, timeout=5).get('online'))
            except Exception as e:
                logger.warning(f"自动恢复前探测打印机 {printer_name} 在线状态失败：{e}")
        if is_online:
            logger.warning(f"打印机 {printer_name} 在线但 CUPS 队列已停用，尝试自动重新启用")
            if try_recover_disabled_printer(printer_name):
                time.sleep(0.3)
                queue_info = get_printer_queue(printer_name)

    printer_data['queue'] = queue_info.get('queue', [])
    if queue_info.get('status') != 'unknown':
        printer_data['status'] = queue_info.get('status')

    return jsonify(printer_data)

@app.route('/api/upload-cancel/<token>', methods=['DELETE'])
def api_upload_cancel(token):
    """取消上传，标记取消并清理已注册的文件（不 pop token，留给 api_upload 结束清理）"""
    with _upload_tokens_lock:
        entry = _upload_tokens.get(token)
        if not entry:
            return jsonify({'success': True})
        entry['cancelled'] = True
        files = list(entry['files'])
        entry['files'].clear()
    for path in files:
        try:
            if os.path.exists(path):
                os.remove(path)
                logger.info(f"已清理取消上传的残留文件：{path}")
        except Exception as e:
            logger.warning(f"清理残留文件失败：{path}, {e}")
    return jsonify({'success': True})


@app.route('/api/upload', methods=['POST'])
def api_upload():
    """上传文件"""
    lang = get_request_lang()
    if 'file' not in request.files:
        return _api_error('error.no_file', 400)
    
    file = request.files['file']
    if file.filename == '':
        return _api_error('error.no_file_selected', 400)
    
    if file and allowed_file(file.filename):
        token = request.form.get('upload_token', '')

        try:
            # 获取文件名和扩展名（使用自定义 safe_filename 保留中文等非ASCII字符）
            original_filename = file.filename
            filename = safe_filename(original_filename, app.config['ALLOWED_EXTENSIONS'])
            if not filename:
                return _api_error('error.unsupported_file_type', 400)

            # 添加时间戳避免文件名冲突
            name, ext = os.path.splitext(filename)
            timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            filename = f"{name}_{timestamp}{ext}"
            
            filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)

            # 文件名校验通过后才登记 token，避免非法请求把 token 永久留在字典里；
            # 使用 setdefault 而不是覆盖，避免重复 token 让旧 entry 的文件失去引用。
            if token:
                with _upload_tokens_lock:
                    _upload_tokens.setdefault(token, {'cancelled': False, 'files': []})

            try:
                file.save(filepath)
            except Exception:
                # save 过程中可能已写出半截文件，此时路径还未注册，需要显式删除
                if os.path.exists(filepath):
                    try:
                        os.remove(filepath)
                    except Exception as cleanup_error:
                        logger.warning(f"删除半截上传文件失败：{filepath}, {cleanup_error}")
                raise

            if token and _register_upload_file(token, filepath):
                _cleanup_upload(token)
                # token 可能在并发取消时已被移除，_cleanup_upload 找不到 entry，
                # 这里再兜底删除本次刚写入的文件
                if os.path.exists(filepath):
                    try:
                        os.remove(filepath)
                    except Exception as cleanup_error:
                        logger.warning(f"删除已取消的上传文件失败：{filepath}, {cleanup_error}")
                return _api_error('error.upload_cancelled', 499)
            
            # All file types: trigger conversion to PDF and generate preview images
            if is_document_file(filename) or ext.lower().endswith('.pdf') or is_image_file(filename):
                # Get base name for matching (remove original extension, keep timestamp)
                base_name = os.path.splitext(filename)[0]
                pdf_filename = f"{base_name}.pdf"

                conversion_warning = None

                # For Office documents, convert using LibreOffice
                if is_document_file(filename):
                    pdf_path = convert_to_pdf(filepath, app.config['PREVIEW_FOLDER'])
                    if not pdf_path:
                        logger.error(f"上传时文档转换失败：{filename} - LibreOffice 转换未生成 PDF 文件")
                        logger.error(f"原始文件路径：{filepath}")
                        logger.error(f"预期 PDF 路径：{os.path.join(app.config['PREVIEW_FOLDER'], pdf_filename)}")
                        conversion_warning = t('warning.doc_conversion_failed', lang)
                    else:
                        if token and _register_upload_file(token, pdf_path):
                            _cleanup_upload(token)
                            return _api_error('error.upload_cancelled', 499)
                        logger.info(f"文档转换成功，生成预览图片：{pdf_path}")
                        images = convert_pdf_to_images(pdf_path, app.config['PREVIEW_FOLDER'], pdf_filename=pdf_filename)
                        if token and images and _register_upload_files(token, images):
                            _cleanup_upload(token)
                            return _api_error('error.upload_cancelled', 499)

                # For images, convert using img2pdf
                elif is_image_file(filename):
                    pdf_path = convert_image_to_pdf(filepath, app.config['PREVIEW_FOLDER'])
                    if not pdf_path:
                        logger.error(f"上传时图片转换失败：{filename}")
                        conversion_warning = t('warning.image_conversion_failed', lang)
                    else:
                        if token and _register_upload_file(token, pdf_path):
                            _cleanup_upload(token)
                            return _api_error('error.upload_cancelled', 499)
                        logger.info(f"图片转换成功，生成预览图片：{pdf_path}")
                        images = convert_pdf_to_images(pdf_path, app.config['PREVIEW_FOLDER'], pdf_filename=pdf_filename)
                        if token and images and _register_upload_files(token, images):
                            _cleanup_upload(token)
                            return _api_error('error.upload_cancelled', 499)

                # For PDFs, copy to previews and generate images
                elif ext.lower().endswith('.pdf'):
                    pdf_path = os.path.join(app.config['PREVIEW_FOLDER'], pdf_filename)
                    # 用 is_valid_pdf 而非 exists：上一次复制被中断时 previews/ 里
                    # 可能留着截断的同名 PDF，若跳过复制会让用户反复重传也修不好
                    # （get_printable_file 会一直拒绝这个损坏文件）
                    if not is_valid_pdf(pdf_path):
                        try:
                            shutil.copy2(filepath, pdf_path)
                            if token and _register_upload_file(token, pdf_path):
                                _cleanup_upload(token)
                                return _api_error('error.upload_cancelled', 499)
                            logger.info(f"PDF 复制成功：{pdf_path}")
                        except Exception as copy_error:
                            logger.error(f"PDF 复制失败：{copy_error}")
                            conversion_warning = t('warning.pdf_copy_failed', lang)

                    if is_valid_pdf(pdf_path):
                        logger.info(f"PDF 文件，生成预览图片：{pdf_path}")
                        images = convert_pdf_to_images(pdf_path, app.config['PREVIEW_FOLDER'], pdf_filename=pdf_filename)
                        if token and images and _register_upload_files(token, images):
                            _cleanup_upload(token)
                            return _api_error('error.upload_cancelled', 499)
                    else:
                        logger.warning(f"PDF 文件不存在：{pdf_filename}")
                        if not conversion_warning:
                            conversion_warning = t('warning.pdf_missing_preview', lang)

                # Get preview images (only if no conversion warning)
                preview_images = []
                if not conversion_warning:
                    preview_images = get_preview_images(pdf_filename)
                    # 转换成功却未能生成任何预览图（如系统缺少 poppler-utils / pdftoppm），
                    # 给出明确警告，避免前端显示“上传成功”却看不到预览
                    if not preview_images:
                        conversion_warning = t('warning.preview_image_failed', lang)
            
            response_data = {
                'success': True,
                'filename': filename
            }
            if preview_images:
                response_data['preview_images'] = preview_images
                response_data['preview_images_count'] = len(preview_images)
            
            # Add warning if conversion failed
            if conversion_warning:
                response_data['warning'] = conversion_warning

            # 成功，清除 token
            if token:
                with _upload_tokens_lock:
                    _upload_tokens.pop(token, None)

            return jsonify(response_data)
        except Exception as e:
            if token:
                _cleanup_upload(token)
            return _api_error('error.file_save_failed', 500, detail=str(e))
    
    return _api_error('error.unsupported_file_type', 400)

@app.route('/api/preview/<path:filename>', methods=['GET'])
def api_preview(filename):
    """获取文件预览"""
    lang = get_request_lang()
    try:
        # 安全检查：移除路径遍历字符
        filename = os.path.basename(filename)

        # 检查是否是预览图片（格式：{base_name}-{page}.png）
        # 预览图片保存在 previews/ 目录
        # 判断规则：文件名中包含 -数字.png 格式
        if re.search(r'-\d+\.png$', filename, re.IGNORECASE):
            # 预览图片在 previews/ 目录中
            image_path = get_safe_path(app.config['PREVIEW_FOLDER'], filename)
            if image_path and os.path.exists(image_path):
                ext = filename.rsplit('.', 1)[1].lower()
                mime_types = {
                    'jpg': 'image/jpeg',
                    'jpeg': 'image/jpeg',
                    'png': 'image/png',
                    'gif': 'image/gif',
                    'bmp': 'image/bmp',
                    'svg': 'image/svg+xml'
                }
                return send_from_directory(
                    app.config['PREVIEW_FOLDER'],
                    filename,
                    mimetype=mime_types.get(ext, 'application/octet-stream')
                )
            else:
                logger.warning(f"预览图片不存在：{filename}, 路径：{image_path}")
                return _api_error('error.preview_image_missing', 404)
        
        # 对于 PDF 和文档文件，使用 get_preview_file 获取预览 PDF
        preview_file = get_preview_file(filename)
        
        if not preview_file:
            # 无法获取预览文件 - 可能是文件不存在或转换失败
            ext = filename.rsplit('.', 1)[1].lower() if '.' in filename else ''
            convertible_extensions = ['doc', 'docx', 'ppt', 'pptx', 'xls', 'xlsx', 'rtf', 'txt',
                                       'jpg', 'jpeg', 'png', 'gif', 'bmp', 'svg']
            
            if ext in convertible_extensions:
                # 检查是否是文件不存在
                upload_path = get_safe_path(app.config['UPLOAD_FOLDER'], filename)
                if not upload_path or not os.path.exists(upload_path):
                    return jsonify({
                        'error': t('error.file_not_found', lang),
                        'message': t('error.file_missing_message', lang, filename=filename),
                        'error_code': 'error.file_not_found'
                    }), 404
                else:
                    # 文件存在但预览不可用 - 预览文件不存在，需要重新上传
                    return jsonify({
                        'error': t('error.preview_not_found', lang),
                        'message': t('error.preview_not_found_message', lang, filename=filename),
                        'solution': t('error.preview_not_found_solution', lang),
                        'error_code': 'error.preview_not_found'
                    }), 500
            else:
                return _api_error('error.cannot_preview', 404)
        if os.path.exists(preview_file):
            # 获取文件所在的目录
            preview_dir = os.path.dirname(preview_file)
            preview_filename = os.path.basename(preview_file)
            
            # 根据文件类型设置Content-Type
            if preview_file.lower().endswith('.pdf'):
                # 手动创建响应，确保inline显示
                response = send_from_directory(
                    preview_dir, 
                    preview_filename, 
                    mimetype='application/pdf'
                )
                # 强制设置Content-Disposition为inline，移除filename参数
                response.headers['Content-Disposition'] = 'inline'
                return response
            else:
                # 图片文件
                ext = preview_file.rsplit('.', 1)[1].lower()
                mime_types = {
                    'jpg': 'image/jpeg',
                    'jpeg': 'image/jpeg',
                    'png': 'image/png',
                    'gif': 'image/gif',
                    'bmp': 'image/bmp',
                    'svg': 'image/svg+xml'
                }
                return send_from_directory(
                    preview_dir, 
                    preview_filename, 
                    mimetype=mime_types.get(ext, 'application/octet-stream')
                )
        else:
            return _api_error('error.preview_not_found', 404)
    except Exception as e:
        logger.error(f"获取预览失败: {e}")
        return _api_error('error.preview_failed', 500, detail=str(e))

@app.route('/api/files', methods=['GET'])
def api_list_files():
    """获取已上传的文件列表"""
    try:
        files = []
        upload_folder = app.config['UPLOAD_FOLDER']

        if os.path.exists(upload_folder):
            for filename in os.listdir(upload_folder):
                filepath = os.path.join(upload_folder, filename)
                if os.path.isfile(filepath):
                    # 获取文件信息
                    stat = os.stat(filepath)
                    # 内联文件类型判断
                    ext = filename.rsplit('.', 1)[1].lower() if '.' in filename else ''
                    if ext in ['pdf']:
                        file_type = 'pdf'  # lowercase for frontend comparison
                    elif ext in ['jpg', 'jpeg', 'png', 'gif', 'bmp', 'svg']:
                        file_type = 'image'  # lowercase for frontend comparison
                    elif ext in ['txt', 'doc', 'docx', 'ppt', 'pptx', 'xls', 'xlsx', 'rtf']:
                        file_type = 'document'  # lowercase for frontend comparison
                    else:
                        file_type = 'other'  # lowercase for frontend comparison
                    # Get preview images for document, image and PDF files
                    preview_images = []
                    if file_type == 'document' or file_type == 'image' or file_type == 'pdf':
                        # Use full filename with timestamp
                        pdf_filename = os.path.splitext(filename)[0] + '.pdf'
                        preview_images = get_preview_images(pdf_filename)
                    
                    file_info = {
                        'filename': filename,
                        'size': stat.st_size,
                        'mtime': stat.st_mtime,
                        'type': file_type
                    }
                    if preview_images:
                        file_info['preview_images'] = preview_images
                        file_info['preview_images_count'] = len(preview_images)
                    files.append(file_info)

        # 按修改时间倒序排列（最新的在前）
        files.sort(key=lambda x: x['mtime'], reverse=True)

        return jsonify({'success': True, 'files': files})
    except Exception as e:
        logger.error(f"获取文件列表失败: {e}")
        return _api_error('error.list_files_failed', 500, detail=str(e))

@app.route('/api/files/<path:filename>', methods=['DELETE'])
def api_delete_file(filename):
    """删除上传的文件"""
    # 先取出纯文件名：路由用的是 <path:filename>，会保留 "/" 和 ".."。
    # 后续删除预览 PDF、预览图片、/tmp 抽取文件都要用它拼路径或 glob，
    # 若不先 basename，形如 "../secret/victim.pdf" 的请求会让 glob 解析到
    # PREVIEW_FOLDER 之外，造成越界删除。get_safe_path 内部虽有 basename，
    # 但只覆盖 filepath 这一处。
    filename = os.path.basename(filename)

    # 获取安全的文件路径
    filepath = get_safe_path(app.config['UPLOAD_FOLDER'], filename)
    
    if not filepath:
        logger.warning(f"非法文件路径访问尝试: {filename}")
        return _api_error('error.invalid_file_path', 403)
    
    # 检查是否有正在进行的打印任务
    lang = get_request_lang()
    with print_jobs_lock:
        for job_id, job in print_jobs.items():
            if job['filename'] == filename:
                if job['status'] in ['submitted', 'processing', 'queued', 'held', 'stopped']:
                    logger.warning(f"文件 {filename} 正在打印中，无法删除 (任务状态：{job['status']})")
                    return _api_error(
                        'error.file_in_use', 400,
                        status=t(f"status.{job['status']}", lang)
                    )
    
    if os.path.exists(filepath):
        try:
            # 删除原始文件
            os.remove(filepath)
            
            # 同时删除对应的预览文件（如果存在）
            # 对于文档文件和 PDF 文件，预览文件会保存在 PREVIEW_FOLDER
            name, ext = os.path.splitext(filename)
            # 检查是否需要删除预览文件（文档、图片或 PDF）
            is_document = is_document_file(filename)
            is_image = is_image_file(filename)
            is_pdf = ext.lower().endswith('.pdf')
            if is_document or is_image or is_pdf:
                # 预览文件是转换后的 PDF
                # Use consistent naming with api_print()
                base_name = os.path.splitext(filename)[0]
                preview_pdf_filename = f"{base_name}.pdf"
                preview_pdf = get_safe_path(app.config['PREVIEW_FOLDER'], preview_pdf_filename)
                if preview_pdf and os.path.exists(preview_pdf):
                    try:
                        os.remove(preview_pdf)
                        logger.info(f"已删除预览文件：{preview_pdf}")
                    except Exception as e:
                        logger.warning(f"删除预览文件失败：{e}")

            # Delete preview images (generated by pdftoppm)
            # Images are named: {filename}-1.png, {filename}-2.png, ...
            image_base_name = os.path.splitext(filename)[0]  # Keep timestamp
            # Use glob.escape to handle special characters in filename
            image_pattern = os.path.join(app.config['PREVIEW_FOLDER'], f"{glob.escape(image_base_name)}-*.png")
            image_files = glob.glob(image_pattern)
            for img_file in image_files:
                try:
                    os.remove(img_file)
                    logger.info(f"已删除预览图片：{img_file}")
                except Exception as e:
                    logger.warning(f"删除预览图片失败：{e}")

            # 清理打印时可能产生的 /tmp 抽取页 PDF（extract_pdf_pages_to_tmp 生成，
            # 文件名形如 print_{base}_{uuid}_pages_{range}.pdf），避免残留
            tmp_pattern = f"/tmp/print_{glob.escape(image_base_name)}_*"
            for tmp_file in glob.glob(tmp_pattern):
                try:
                    os.remove(tmp_file)
                    logger.info(f"已清理临时抽取文件：{tmp_file}")
                except Exception as e:
                    logger.warning(f"清理临时抽取文件失败：{tmp_file}, {e}")

            return jsonify({'success': True})
        except Exception as e:
            logger.error(f"删除文件失败: {e}")
            return _api_error('error.delete_file_failed', 500, detail=str(e))
    
    return _api_error('error.file_not_found', 404)

@app.route('/api/files/<path:filename>/download', methods=['GET'])
def api_download_file(filename):
    """下载上传的原始文件"""
    filename = os.path.basename(filename)
    filepath = get_safe_path(app.config['UPLOAD_FOLDER'], filename)

    if not filepath:
        logger.warning(f"非法文件路径访问尝试: {filename}")
        return _api_error('error.invalid_file_path', 403)

    if not os.path.exists(filepath):
        return _api_error('error.file_not_found', 404)

    return send_from_directory(
        app.config['UPLOAD_FOLDER'],
        filename,
        as_attachment=True,
        download_name=filename
    )

def validate_page_range(page_range):
    """验证页面范围格式"""
    # 允许的格式：1, 1-5, 1-5 8, 1-5 8 10-12（空格分隔，不支持逗号）
    # pdftk 语法要求：空格分隔多个页面范围，如 "1-5 8 10-12"
    if ',' in page_range:
        return False
    pattern = r'^(\d+(-\d+)?)(\s+\d+(-\d+)?)*$'
    if not re.match(pattern, page_range):
        return False
    # 页码需从 1 开始，且起始页不能大于结束页（pdftk 不支持倒序范围）
    for token in page_range.split():
        if '-' in token:
            start, end = token.split('-', 1)
            if int(start) < 1 or int(end) < int(start):
                return False
        elif int(token) < 1:
            return False
    return True

@app.route('/api/print', methods=['POST'])
def api_print():
    """提交打印任务"""
    logger.info("=" * 80)
    logger.info("接收到打印请求")
    lang = get_request_lang()

    # 记录原始数据
    logger.info(f"原始数据: {request.data}")

    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            logger.error("打印请求体不是 JSON 对象")
            return _api_error('error.invalid_json', 400)
        logger.info(f"解析后的JSON: {json.dumps(data, indent=2, ensure_ascii=False)}")
    except Exception as e:
        logger.error(f"JSON解析失败: {e}")
        return _api_error('error.invalid_json_format', 400)

    filename = data.get('filename', data.get('filepath'))
    if filename is not None and not isinstance(filename, str):
        return _api_error('error.filename_not_string', 400)
    if filename:
        filename = os.path.basename(filename)
    filepath = get_safe_path(app.config['UPLOAD_FOLDER'], filename) if filename else None
    if not filepath:
        logger.warning(f"非法文件路径访问尝试: {filename}")
        return _api_error('error.invalid_file_path', 403)

    printer_name = data.get('printer')
    if printer_name is not None and not isinstance(printer_name, str):
        return _api_error('error.printer_not_string', 400)
    color_mode = data.get('color_mode', 'mono')  # 默认改为mono（黑白）
    duplex = data.get('duplex', 'two-sided-long-edge')
    orientation = data.get('orientation', 'portrait')
    paper_size = data.get('paper_size', 'A4')
    paper_type = data.get('paper_type', 'plain')
    copies = data.get('copies', 1)  # Default to int, not string
    page_range = data.get('page_range', None)
    if page_range is not None and not isinstance(page_range, str):
        return _api_error('error.page_range_not_string', 400)
    
    # 空字符串视为 None（无页面范围限制）
    if page_range is not None and not page_range.strip():
        page_range = None
    
    mirror = data.get('mirror', False)
    print_scaling = data.get('print_scaling', 'auto-fit')

    # 记录解析后的参数
    logger.info(f"解析后的参数:")
    logger.info(f"  filename: {filename}")
    logger.info(f"  filepath: {filepath}")
    logger.info(f"  printer_name: {printer_name}")
    logger.info(f"  color_mode: {color_mode}")
    logger.info(f"  duplex: {duplex}")
    logger.info(f"  orientation: {orientation}")
    logger.info(f"  paper_size: {paper_size}")
    logger.info(f"  paper_type: {paper_type}")
    logger.info(f"  copies: {copies}")
    logger.info(f"  page_range: {page_range}")
    logger.info(f"  mirror: {mirror}")
    logger.info(f"  print_scaling: {print_scaling}")

    # 基本参数验证
    if not filepath or not printer_name:
        return _api_error('error.missing_params', 400)

    # 防御性校验打印机名格式（即使后续 CUPS 列表校验被跳过，也拒绝畸形名，避免异常值传入 lp）
    # 禁止前导 '-'，防止打印机名被当作命令行选项；长度限制避免异常超长参数
    if not re.match(r'^(?!-)[A-Za-z0-9_.\-]{1,127}$', printer_name or ''):
        logger.warning(f"打印机名包含非法字符：{printer_name}")
        return _api_error('error.invalid_printer_name', 400)

    # 校验打印机必须存在于 CUPS 打印机列表（防止提交到不存在的队列/注入）
    try:
        available_printers = {p['name'] for p in get_printers_fast()}
    except Exception as e:
        # 获取打印机列表失败时拒绝请求（fail-closed），避免绕过队列存在性校验
        logger.error(f"校验打印机列表失败：{e}")
        return _api_error('error.printer_list_unavailable', 503)

    if not available_printers:
        # get_printers_fast 内部会吞掉 CUPS 异常并返回空列表，
        # 因此空列表按“无法获取列表”处理，避免把 CUPS 故障误报成打印机不存在
        logger.error("CUPS 打印机列表为空，无法校验打印请求")
        return _api_error('error.printer_list_unavailable', 503)

    if printer_name not in available_printers:
        logger.warning(f"打印请求使用了不存在的打印机：{printer_name}")
        return _api_error('error.printer_not_found_name', 400, printer=printer_name)

    if not os.path.exists(filepath):
        return _api_error('error.file_not_found', 404)
    
    # 注意：预览文件检查在 get_printable_file() 中进行，避免重复检查
    # 验证纸张大小
    valid_paper_sizes = ['auto', 'A4', 'A3', 'A2', 'A1', 'A5', 'A6', 'B4', 'B5', '3.5x5', '4x6', '5x7', '8x10', 'Letter', 'Legal', 'Executive', 'Tabloid']
    if paper_size not in valid_paper_sizes:
        return _api_error('error.invalid_paper_size', 400, sizes=', '.join(valid_paper_sizes))

    # 验证纸张材质
    valid_paper_types = ['plain', 'photo', 'glossy', 'matte', 'transparency', 'envelope', 'cardstock', 'labels', 'auto']
    if paper_type not in valid_paper_types:
        return _api_error('error.invalid_paper_type', 400, types=', '.join(valid_paper_types))

    # 验证打印份数
    try:
        copies = int(copies)
        if copies < 1 or copies > 99:
            return _api_error('error.invalid_copies_range', 400)
    except (ValueError, TypeError):
        return _api_error('error.invalid_copies_type', 400)

    # 验证色彩模式
    if color_mode not in ['color', 'mono']:
        return _api_error('error.invalid_color_mode', 400)

    # 验证双面设置
    if duplex not in ['one-sided', 'two-sided-long-edge', 'two-sided-short-edge']:
        return _api_error('error.invalid_duplex', 400)

    # 验证打印方向
    if orientation not in ['portrait', 'landscape']:
        return _api_error('error.invalid_orientation', 400)

    # 验证打印缩放设置
    valid_print_scalings = ['none', 'fill', 'fit', 'auto-fit', 'auto']
    if print_scaling not in valid_print_scalings:
        return _api_error('error.invalid_scaling', 400, values=', '.join(valid_print_scalings))

    # 验证页面范围格式（可选）
    if page_range and page_range.strip():
        if not validate_page_range(page_range.strip()):
            return _api_error('error.invalid_page_range', 400)
        page_range = page_range.strip()

    job_id, success = submit_print_job(filepath, printer_name, color_mode, duplex, orientation, paper_size, paper_type, copies, page_range, mirror, print_scaling)

    # 无论成功还是失败都清理终态任务：失败的提交同样是终态记录，
    # 只在成功路径清理会让长期失败的任务占满 JOB_MAX_COUNT 名额
    _sweep_terminal_jobs()

    if success:
        with print_jobs_lock:
            job_data = _sanitize_job(print_jobs[job_id], lang)
        return jsonify({
            'success': True,
            'job_id': job_id,
            'job': job_data
        })
    else:
        with print_jobs_lock:
            failed_job = _sanitize_job(print_jobs[job_id], lang)
        return jsonify({
            'success': False,
            'error': failed_job.get('message', ''),
            'error_code': failed_job.get('message_code')
        }), 500

@app.route('/api/jobs/<job_id>', methods=['DELETE'])
def api_cancel_job(job_id):
    """取消打印任务或删除已完成/失败的任务"""
    # 检查任务是否存在（加锁读取）
    lang = get_request_lang()
    with print_jobs_lock:
        if job_id not in print_jobs:
            return _api_error('error.job_not_found', 404)
        job = print_jobs[job_id].copy()

    # 已完成、发送完成、失败、已取消、超时、状态未知或出错的任务，监控已经结束，
    # 直接删除记录。unknown 也允许手动删除：监控已停止，记录本身不再更新。
    if job['status'] in JOB_TERMINAL_STATES:
        # 先清理临时文件，再删除
        cleanup_temp_file(job_id)
        with print_jobs_lock:
            if job_id in print_jobs:
                del print_jobs[job_id]
                logger.info(f"任务 {job_id} 已删除（状态：{job['status']}）")
        return jsonify({
            'success': True,
            'message': t('job.record_deleted', lang)
        })

    # 保存当前进度
    current_progress = job.get('progress', 0)

    def remove_job_after_delay(job_id, delay_seconds=5):
        """延时删除任务，先清理临时文件"""
        time.sleep(delay_seconds)
        # 删除前先清理临时文件
        cleanup_temp_file(job_id)
        with print_jobs_lock:
            if job_id in print_jobs:
                del print_jobs[job_id]
                logger.info(f"任务 {job_id} 已从列表中删除")

    # 尝试取消 CUPS 任务
    if job.get('cups_job_id'):
        try:
            result = subprocess.run(
                ['cancel', job['cups_job_id']],
                capture_output=True,
                text=True,
                timeout=10,
                env={**os.environ, 'LC_ALL': 'C'}
            )

            if result.returncode == 0:
                with print_jobs_lock:
                    if job_id in print_jobs:
                        print_jobs[job_id]['status'] = 'cancelled'
                        print_jobs[job_id]['progress'] = current_progress
                        print_jobs[job_id].update(_message_fields('job.manual_cancelled'))
                # 清理临时文件
                cleanup_temp_file(job_id)
                # 启动后台线程，5 秒后删除任务
                remove_thread = threading.Thread(target=remove_job_after_delay, args=(job_id, 5))
                remove_thread.daemon = True
                remove_thread.start()
                return jsonify({
                    'success': True,
                    'message': t('job.cancel_requested', lang)
                })
            else:
                # CUPS 取消失败：不要假装取消成功，否则页面显示已取消但打印机仍在出纸。
                # 保持任务记录不变，交给监控线程继续跟踪真实状态。
                stderr_text = result.stderr.strip()
                logger.warning(f"CUPS 取消任务失败：{stderr_text}")
                return _api_error(
                    'error.cancel_failed', 409,
                    detail=stderr_text or t('error.cancel_failed_default_detail', lang)
                )
        except Exception as e:
            logger.error(f"取消任务异常：{e}")
            return _api_error('error.cancel_exception', 500, detail=str(e))
    else:
        # 能走到这里的非终态任务都带 CUPS 任务 ID；缺失说明数据异常，
        # 不能假装已取消（否则页面显示已取消但打印机可能仍在出纸）。
        return _api_error(
            'error.cancel_failed', 409,
            detail=t('error.cancel_failed_default_detail', lang)
        )

@app.route('/api/jobs', methods=['GET'])
def api_all_jobs():
    """获取所有任务（按查看者语言渲染任务消息）"""
    lang = get_request_lang()
    with print_jobs_lock:
        jobs = [_sanitize_job(j, lang) for j in print_jobs.values()]
    return jsonify({'jobs': jobs})

@app.route('/healthz')
def healthz():
    """容器健康检查：Web 服务可响应，且 CUPS 守护进程可用"""
    try:
        cups_ok = subprocess.run(
            ['lpstat', '-r'], capture_output=True, timeout=3
        ).returncode == 0
    except Exception:
        cups_ok = False
    return jsonify({
        'status': 'ok' if cups_ok else 'degraded',
        'cups': cups_ok
    }), (200 if cups_ok else 503)


if __name__ == '__main__':
    print("=" * 60)
    print("Web 打印服务启动中...")
    print("=" * 60)
    print(f"服务地址：http://localhost:5000")
    print(f"上传目录：{os.path.abspath(app.config['UPLOAD_FOLDER'])}")
    print("=" * 60)

    app.run(host='0.0.0.0', port=5000, debug=False, threaded=True)
