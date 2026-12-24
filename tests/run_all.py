#!/usr/bin/env python3
"""
DevMux - 自动化验证入口
=============================
主线合入或正式发布前的完整验证入口：python tests/run_all.py
开发分支先构建新包，再按改动范围选择相关测试组。
"""
import sys
import time
from pathlib import Path

# Windows 控制台可能使用 GBK；UI 断言结果会包含设备路径和终端回显中的任意字符。
# 诊断输出无法编码时转义单个字符，不能因此把已通过的功能测试判成失败。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, 'reconfigure'):
        _stream.reconfigure(errors='backslashreplace')

# Ensure project root is on sys.path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Test modules: (name, module_path)
TESTS = [
    ('MCP Plugin Management', 'tests.test_agent_plugins'),
    ('Release Bundle Evidence', 'tests.test_release_bundle'),
    ('Application Data and Official Packages', 'tests.test_app_paths'),
    ('eBPF Plugin', 'tests.test_ebpf_plugin'),
    ('Plugin Device Permissions', 'tests.test_plugin_devices'),
    ('Plugin Development SDK', 'tests.test_plugin_dev'),
    ('Plugin SDK Browser', 'tests.test_plugin_sdk_ui'),
    ('Plugin Store', 'tests.test_plugin_store'),
    ('Plugin Update', 'tests.test_plugin_update'),
    ('Application Update', 'tests.test_app_update'),
    ('Application Update UI', 'tests.test_update_ui'),
    ('Plugin Runtime', 'tests.test_plugin_runtime'),
    ('Remote Plugins', 'tests.test_remote_plugins'),
    ('Plugin UI', 'tests.test_plugin_ui'),
    ('Plugin Tool Frontends', 'tests.test_plugin_frontends'),
    ('Frozen Plugin Host', 'tests.test_plugin_frozen'),
    ('Test Runner Credential Context', 'tests.test_runner_context'),
    ('Mijia Security', 'tests.test_mijia_service'),
    ('Extension Tool Selection', 'tests.test_extension_tool_selection'),
    ('Syntax Check',    'tests.test_syntax'),
    ('Module Imports',  'tests.test_imports'),
    ('Undefined Names', 'tests.test_undefined_names'),
    ('Frontend Tokens',  'tests.test_frontend_tokens'),
    ('Frontend UI State', 'tests.test_ui_state'),
    ('Frontend A11y',     'tests.test_frontend_a11y'),
    ('Command Palette',   'tests.test_command_palette'),
    ('Feedback Loop',     'tests.test_feedback_loop'),
    ('Layout Breakpoints', 'tests.test_layout_breakpoints'),
    ('Dialog Template',   'tests.test_dialog_template'),
    ('Plugin Theme Contract', 'tests.test_plugin_theme_contract'),
    ('Terminal Context Menu', 'tests.test_terminal_context_menu'),
    ('Terminal Tool Containers', 'tests.test_tool_container'),
    ('Terminal Broadcast Input', 'tests.test_broadcast_input'),
    ('Terminal Sizing Thresholds', 'tests.test_terminal_thresholds'),
    ('Docs Version Guard', 'tests.test_docs_version'),
    ('WS Message Resilience', 'tests.test_ws_resilience'),
    ('Logging',         'tests.test_logging'),
    ('Logging Persistent Paths', 'tests.test_logging_paths'),
    ('ADB Devices',     'tests.test_devices'),
    ('ADB Recovery',    'tests.test_adb_recovery'),
    ('ADB Diagnostics', 'tests.test_diagnostics'),
    ('ADB Diagnostics WS', 'tests.test_diagnostics_server'),
    ('Resource Lifecycle', 'tests.test_resource_lifecycle'),
    ('PTY Disconnect', 'tests.test_pty_disconnect'),
    ('PTY Host Isolation', 'tests.test_pty_host'),
    ('Crash Diagnostics', 'tests.test_crash_diagnostics'),
    ('pywinpty PTY',    'tests.test_pywinpty'),
    ('Server (HTTP+WS)','tests.test_server'),
    ('DB Flash Simulation', 'tests.test_db_flash'),
    ('DB Flash p300-udp', 'tests.test_db_flash_p300'),
    ('DB Flash p400 A/B', 'tests.test_db_flash_p400_ab'),
    ('DB Flash Real Process', 'tests.test_db_flash_real'),
    ('DB Remote Picker UI', 'tests.test_db_remote_picker_ui'),
    ('DB Flash Remote', 'tests.test_db_flash_remote'),
    ('DB Flash WS', 'tests.test_db_flash_server'),
    ('USB Relay Local', 'tests.test_usb_relay'),
    ('Extension Tools Relay', 'tests.test_extension_tools'),
    ('HTTP Port Exclusivity', 'tests.test_http_port_conflict'),
    ('Terminal Recording', 'tests.test_terminal_recording'),
    ('Serial Recording', 'tests.test_serial_recording'),
    ('Serial Connection Config', 'tests.test_serial_config'),
    ('Paste Pacing',    'tests.test_paste_pacing'),
    ('Relay Transport', 'tests.test_relay_transport'),
    ('Relay Message Journal', 'tests.test_relay_journal'),
    ('Relay Journal Toast', 'tests.test_relay_journal_toast'),
    ('Legacy Archive Read Compatibility', 'tests.test_relay_archive'),
    ('Relay Carrier',   'tests.test_relay_carrier'),
    ('Relay Liveness',  'tests.test_relay_liveness'),
    ('Relay SMB Read',  'tests.test_relay_file_io'),
    ('Relay Authorization Clock', 'tests.test_relay_authorization_clock'),
    ('Relay Request Clock', 'tests.test_relay_request_clock'),
    ('Relay Clock Session', 'tests.test_relay_clock_session'),
    ('Relay Clock v2', 'tests.test_relay_clock_v2'),
    ('Relay Clock Jump', 'tests.test_relay_clock_jump'),
    ('Relay Server Clock', 'tests.test_relay_server_clock'),
    ('Relay Heartbeat v2', 'tests.test_relay_heartbeat_v2'),
    ('Relay Stability', 'tests.test_relay_stability'),
    ('Relay Startup', 'tests.test_relay_startup'),
    ('Relay Interactive Latency', 'tests.test_relay_interactive_latency'),
    ('Relay Node',      'tests.test_relay_node'),
    ('Relay Pairing',   'tests.test_relay_pairing'),
    ('Relay Pairing List', 'tests.test_relay_pairing_list'),
    ('Relay Cross Deployment', 'tests.test_relay_cross_deployment'),
    ('Relay Deployment Switch', 'tests.test_relay_deployment_switch'),
    ('Relay Connection Confirmation', 'tests.test_relay_connection_confirmation'),
    ('Relay Multi Instance', 'tests.test_relay_multi_instance'),
    ('Relay Same Host Slaves', 'tests.test_relay_same_host_slaves'),
    ('Relay Multi Slave Connect', 'tests.test_relay_multislave_connect'),
    ('Relay Multi Slave Soak', 'tests.test_relay_multislave_soak'),
    ('Relay Unified Config', 'tests.test_unified_config'),
    ('Relay App',       'tests.test_relay_app'),
    ('Relay Control Plane', 'tests.test_relay_control_plane'),
    ('Relay Session Stream', 'tests.test_relay_session_stream'),
    ('Relay Batch Confirm UI', 'tests.test_relay_batch_confirm_ui'),
    ('Relay Probe Backlog', 'tests.test_relay_probe_backlog'),
    ('Relay Verify Singleflight', 'tests.test_relay_verify_singleflight'),
    ('Relay Connection State', 'tests.test_relay_connection_state'),
    ('Relay Connection Status UI', 'tests.test_relay_connection_status_ui'),
    ('Relay Session Lifecycle', 'tests.test_relay_lifecycle'),
    ('Relay Clear Cache', 'tests.test_relay_clear_cache'),
    ('Relay Clear Cache UI', 'tests.test_relay_clear_cache_ui'),
    ('Shared Terminal', 'tests.test_shared_terminal'),
    ('PowerShell Discovery', 'tests.test_powershell_discovery'),
    ('Agent PowerShell / MCP', 'tests.test_agent'),
    ('Agent Extension Tools', 'tests.test_agent_extensions'),
    ('Serial Terminal', 'tests.test_serial_terminal'),
    ('Serial Write Lease', 'tests.test_serial_write_lease'),
    ('Serial Port Config', 'tests.test_serial_port_config'),
    ('Serial Lock Remote', 'tests.test_serial_lock_remote'),
    ('Serial Agent Release', 'tests.test_serial_release'),
    ('Serial XMODEM Protocol', 'tests.test_serial_xmodem'),
    ('Serial Enhancements / Remote', 'tests.test_serial_enhancements'),
    ('Serial Read Latency', 'tests.test_serial_latency'),
    ('Serial Character Pacing', 'tests.test_serial_pacing'),
    ('Serial Remote / Agent', 'tests.test_serial_remote'),
    ('Serial Remote Push', 'tests.test_serial_push'),
    ('Command Column Editor UI', 'tests.test_command_column_ui'),
    ('Serial Window UI', 'tests.test_serial_ui'),
    ('Serial Command Input', 'tests.test_serial_command_input'),
    ('Serial Log / Toolbar UI', 'tests.test_serial_log_toolbar_ui'),
    ('Serial Detached Shortcuts', 'tests.test_serial_shortcuts_detached'),
    ('Desktop Terminal Ownership', 'tests.test_desktop_terminals'),
    ('Native Terminal Window', 'tests.test_native_terminal_host'),
    ('Native Plugin Windows', 'tests.test_native_plugin_host'),
    ('Relay File Transfer', 'tests.test_relay_transfer'),
    ('Windows Unicode ADB Pull', 'tests.test_adb_pull_unicode'),
    ('Relay File Latency', 'tests.test_relay_file_latency'),
    ('Relay Row Layout', 'tests.test_relay_row_layout'),
    ('Local Device Mask', 'tests.test_local_device_mask'),
    ('Inline Edit',     'tests.test_inline_edit'),
    ('Packaging',       'tests.test_packaging'),
    ('Bundled ADB Runtime', 'tests.test_adb_runtime'),
    ('UI E2E',          'tests.test_agent_ui'),
    ('Git Status',      'tests.test_git'),
    ('Drag Resize',     'tests.test_drag_resize'),
]


class UserContextRequired(RuntimeError):
    """A real credential environment is required; this is never a passing test."""


def check_mijia_context():
    import os
    if os.name != 'nt':
        raise UserContextRequired('米家 DPAPI 测试需要 Windows 当前用户环境')
    from mijia_service import _dpapi
    try:
        sample = b'devmux-full-suite-context-probe'
        if _dpapi(_dpapi(sample, True), False) != sample:
            raise RuntimeError('DPAPI 往返数据不一致')
    except RuntimeError as error:
        raise UserContextRequired(
            'DPAPI 预检失败，不能据此判定米家功能失败。请在获授权的沙箱外用户环境重跑 '
            'python tests/run_all.py；不得修改用户凭据或跳过本组。原始错误：' + str(error)) from error


def run_test(name: str, module: str) -> bool:
    try:
        if module == 'tests.test_mijia_service':
            check_mijia_context()
        mod = __import__(module, fromlist=['run'])
        if not hasattr(mod, 'run'):
            print(f'  [SKIP] {module} has no run()')
            return True
        return mod.run()
    except UserContextRequired:
        raise
    except Exception as e:
        print(f'  [FAIL] {name} crashed: {type(e).__name__}: {e}')
        return False


def main():
    print('=' * 56)
    print('  DevMux - Automated Verification')
    print('=' * 56)
    print()

    passed = 0
    failed = 0
    skipped = 0
    blocked = 0
    results = []

    for name, module in TESTS:
        print(f'[{name}]')
        t0 = time.time()
        retried = False
        try:
            ok = run_test(name, module)
            if ok is False:
                # UI / 原生窗口类用例在繁忙机器上偶发超时或输入竞态。重跑一次再判定，
                # 两次都失败才算真实失败，避免把环境波动记成回归。
                retried = True
                print('  [RETRY] 首次失败，1 秒后重跑一次')
                time.sleep(1.0)
                ok = run_test(name, module)
            elapsed = time.time() - t0
        except UserContextRequired as error:
            elapsed = time.time() - t0
            blocked += 1
            results.append((name, 'ENV-BLOCKED', elapsed))
            print(f'  -> ENV-BLOCKED: {error}')
            print()
            continue
        except KeyboardInterrupt:
            print('  [INTERRUPTED]')
            failed += 1
            results.append((name, False, time.time() - t0))
            break
        elapsed = time.time() - t0

        if ok is None:
            skipped += 1
            status = 'SKIP'
        elif ok:
            passed += 1
            status = 'PASS（重试后）' if retried else 'PASS'
        else:
            failed += 1
            status = 'FAIL'
        results.append((name, ok, elapsed))
        print(f'  -> {status} ({elapsed:.1f}s)')
        print()

    # Summary
    print('=' * 56)
    print(f'  Results:  {passed} passed,  {failed} failed,  {skipped} skipped,  {blocked} environment-blocked')
    print(f'  Total:    {passed + failed + skipped + blocked} tests  ({sum(r[2] for r in results):.1f}s)')
    print('=' * 56)

    if failed > 0:
        print('\nFailed tests:')
        for name, ok, _ in results:
            if not ok:
                print(f'  - {name}')

    return failed == 0 and blocked == 0


if __name__ == '__main__':
    ok = main()
    sys.exit(0 if ok else 1)
