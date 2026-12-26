"""ZV-E10 connection lifecycle and bounded camera file operations.

No driver installation, raw memory/partition writes, updater or firmware patch
API is exposed. All camera paths are program-owned, never user shell input.
"""
import base64
import contextlib
import hashlib
import re
import sys
import time
import uuid


class CameraError(RuntimeError):
    pass


def prepare():
    import libusb_package
    import usb.backend.libusb1
    backend = usb.backend.libusb1.get_backend(find_library=libusb_package.find_library)
    if backend is None:
        raise CameraError('找不到随软件提供的 USB 通信组件。')


def probe():
    import libusb_package
    import usb.util
    rows = []
    for device in libusb_package.find(find_all=True, idVendor=0x054c):
        row = {'pid': device.idProduct, 'accessible': False}
        try:
            device.get_active_configuration()
            row['accessible'] = True
        except Exception as exc:
            row['error'] = repr(exc)
        finally:
            usb.util.dispose_resources(device)
        rows.append(row)
    return rows


def require_device(rows):
    if not rows:
        raise CameraError('未发现相机。请开机、连接 USB，并选择“大容量存储”。')
    if len(rows) != 1:
        raise CameraError('请只连接一台索尼相机后再试。')
    row = rows[0]
    if row['pid'] == 0x0994:
        raise CameraError('目前只有充电连接。请开机后重连 USB，选择“大容量存储”。')
    if row['pid'] not in (0x0d95, 0x0336):
        raise CameraError('此 USB 设备不是受支持的 ZV-E10 连接。')
    if not row['accessible']:
        raise CameraError('无法访问相机。请参照使用说明检查该相机的 libusb-win32 驱动。')
    return row['pid']


class CameraIO:
    def __init__(self, camera, log):
        self.camera, self.log = camera, log
        self.terminal = False
        camera.read_hasp()
        camera.set_terminal(False)

    def terminal_off(self):
        self.camera.set_terminal(False)
        self.terminal = False

    def terminal_on(self):
        if self.terminal:
            return
        self.terminal = True
        self.camera.set_terminal(True)
        end = time.monotonic() + 2
        while time.monotonic() < end:
            self.camera.read_terminal()

    def command(self, command):
        self.terminal_on()
        token = 'ZVETOOL_' + uuid.uuid4().hex
        trailer = f"printf '\\n%s%s:%d\\n' '{token[:10]}' '{token[10:]}' \"$?\""
        self.camera.write_terminal((command + '\n' + trailer + '\n').encode('ascii'))
        output = bytearray()
        marker = ('\n' + token + ':').encode()
        deadline = time.monotonic() + 45
        while True:
            if time.monotonic() > deadline:
                raise CameraError('相机通信超时。请重新连接后读取状态；详情已记录。')
            output.extend(self.camera.read_terminal())
            if len(output) > 2 * 1024 * 1024:
                raise CameraError('相机返回内容超出预期。')
            if marker in output and b'\n' in output[output.index(marker)+len(marker):]:
                break
        status = int(bytes(output).split(marker, 1)[1].splitlines()[0].strip())
        result = bytes(output).decode('utf-8', errors='replace')
        if status:
            raise CameraError(f'相机校验或操作未通过（返回 {status}）。\n{result[-1200:]}')
        return result

    def marked(self, command):
        tag = uuid.uuid4().hex
        output = self.command(f"printf '%s%s\\n' 'BEGIN_' '{tag}'; {{ {command}; }}; zt_mark_rc=$?; "
                              f"printf '%s%s\\n' 'END_' '{tag}'; (exit \"$zt_mark_rc\")")
        lines = output.replace('\r', '').splitlines()
        a, b = lines.index('BEGIN_' + tag), lines.index('END_' + tag)
        if b <= a:
            raise CameraError('相机返回边界错误。')
        return '\n'.join(lines[a+1:b]).strip()

    @staticmethod
    def path(path):
        if not re.fullmatch(r'/[A-Za-z0-9_./-]+', path) or '..' in path.split('/'):
            raise ValueError('Only bounded internal paths are permitted')
        return path

    def sha(self, path):
        path = self.path(path)
        output = self.marked('/bin/busybox sha256sum ' + path)
        match = re.fullmatch(r'([a-f0-9]{64})  ' + re.escape(path), output)
        if not match:
            raise CameraError('无法核对相机文件校验值。')
        return match[1]

    def read_file(self, path, limit=2*1024*1024):
        """Bounded shell reads avoid large Senser FileControl reply failures.

        Hash before, streamed content hash, and hash after must all agree.
        """
        path = self.path(path)
        # The first-generation 2.02 BusyBox build includes wc but not stat.
        size_text = self.marked('/bin/busybox wc -c < ' + path)
        if not size_text.isdecimal() or not 0 < int(size_text) <= limit:
            raise CameraError('相机文件大小不在预期范围内。')
        size = int(size_text)
        before = self.sha(path)
        parts = []
        chunk = 49152
        for block in range((size + chunk - 1)//chunk):
            raw = self.marked(f'/bin/busybox dd if={path} bs={chunk} skip={block} count=1 status=none | /bin/busybox base64')
            data = base64.b64decode(''.join(raw.split()), validate=True)
            if len(data) != min(chunk, size-block*chunk):
                raise CameraError('相机文件读取不完整。')
            parts.append(data)
        data = b''.join(parts)
        if hashlib.sha256(data).hexdigest() != before or self.sha(path) != before:
            raise CameraError('相机文件在读取时发生变化。')
        return data

    def put_temp(self, path, data):
        if not re.fullmatch(r'/tmp_network/zve10tool-[0-9a-f]{32}-[a-z0-9]+', path):
            raise ValueError('Only unique task-owned RAM files may be uploaded')
        if not 0 < len(data) <= 24832:
            raise ValueError('Unbounded audio upload')
        self.command(f'test ! -e {path}')
        self.terminal_off()
        self.camera.write_file(path, data)
        if self.read_file(path, 24832) != data:
            raise CameraError('暂存音效校验失败。')

    def get_volumes(self):
        self.terminal_off()
        result = []
        for unit in (0x2b0038, 0x2b002a):
            a, b = self.camera.read_backup(unit), self.camera.read_backup(unit)
            if a != b or len(a) != 1 or a[0] > 7:
                raise CameraError('当前快门音量数据异常。')
            result.append(a[0])
        return result

    def save_volumes(self, values):
        if len(values) != 2 or any(type(v) is not int or not 0 <= v <= 7 for v in values):
            raise ValueError('Volume must be 0..7')
        self.terminal_off()
        for unit, level in zip((0x2b0038, 0x2b002a), values):
            self.camera.write_backup(unit, bytes([level]))
            if self.camera.read_backup(unit) != bytes([level]):
                raise CameraError('音量写入读回不一致。')
        self.camera.save_backup(0x2b)
        if self.get_volumes() != list(values):
            raise CameraError('音量保存校验失败。')

    def close(self):
        self.terminal_off()


class UsbTransport:
    @contextlib.contextmanager
    def session(self, log):
        prepare()
        import libusb_package
        import usb.util
        from usb_pipes import UsbPipes
        from service_protocol import ServiceLink
        from msc_transport import verify_camera
        pid = require_device(probe())
        handles = []

        def connect(product):
            found = list(libusb_package.find(find_all=True, idVendor=0x054c, idProduct=product))
            if len(found) != 1:
                raise CameraError('相机连接状态变化，请重新连接。')
            handles.append(found[0])
            return UsbPipes(found[0])

        authenticated = None
        interface = None
        try:
            pipes = connect(pid)
            if pid == 0x0d95:
                model = verify_camera(pipes)
                if model != 'ZV-E10':
                    raise CameraError('此工具仅支持第一代 ZV-E10。')
                log('正在连接相机服务接口…')
                switching = ServiceLink(pipes)
                switching.auth_start()
                switching.authenticate()
                deadline = time.monotonic() + 45
                while True:
                    rows = probe()
                    if len(rows) == 1 and rows[0]['pid'] == 0x0336 and rows[0]['accessible']:
                        break
                    if time.monotonic() >= deadline:
                        raise CameraError('服务接口未就绪，请检查 054C:0336 的相机驱动后重连。')
                    if any(row['pid'] == 0x0994 for row in rows):
                        raise CameraError('相机退出为充电连接，请开机后重新连接。')
                    time.sleep(1)
                pipes = connect(0x0336)
            authenticated = ServiceLink(pipes)
            authenticated.auth_start()
            authenticated.authenticate()
            interface = CameraIO(authenticated, log)
            yield interface
        finally:
            original_error = sys.exc_info()[0] is not None
            cleanup_errors = []
            if interface is not None:
                try:
                    interface.close()
                except Exception as exc:
                    cleanup_errors.append(exc)
            if authenticated is not None:
                try:
                    if not authenticated.auth_stop():
                        log('已尝试退出服务接口；设备未返回确认，请按完成提示断电重启。')
                except Exception as exc:
                    cleanup_errors.append(exc)
            for handle in handles:
                try:
                    usb.util.dispose_resources(handle)
                except Exception as exc:
                    cleanup_errors.append(exc)
            for exc in cleanup_errors:
                log('连接收尾未确认：' + (str(exc) or type(exc).__name__))
            if cleanup_errors and not original_error:
                raise CameraError('操作后的连接收尾未完成，请重新连接并读取状态。') from cleanup_errors[0]
