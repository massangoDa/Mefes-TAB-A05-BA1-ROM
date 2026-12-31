"""Cross-platform driver/tool setup for Mefes Installer.

Wired into mefes_installer.py (resolve_tools / driver offers /
--install-drivers):
    from drivers import platform_support, windows_drivers, linux_udev
    os_name = platform_support.detect_os()
    tools = platform_support.ensure_platform_tools(os_name, base_dir)
    # Windows, device not seen: fetch_driver_packages() unelevated,
    # then relaunch elevated to run driver_install_plan() steps.
    # Linux, permission denied: linux_udev.check_status() /
    # install_rules(username).
"""
