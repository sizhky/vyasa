from pathlib import Path
import sys
import os
import tempfile
import threading
import webbrowser
from importlib.metadata import PackageNotFoundError, version as pkg_version
from .config import reload_config, theme_preset_for_working_directory
from .extensions import refresh_extension_runtime
from .logging import configure_logging

_core_app = None
_browser_url = None
_browser_opened = False
_logging_configured = False


def _claim_browser_open(browser_url: str) -> bool:
    """Return True only once for this CLI launch, even across reload workers."""
    sentinel = os.environ.get("VYASA_BROWSER_SENTINEL")
    if not sentinel:
        return True
    try:
        fd = os.open(sentinel, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    except OSError:
        return True
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(browser_url)
    return True


def _ensure_logging_configured():
    global _logging_configured
    if not _logging_configured:
        configure_logging()
        _logging_configured = True

async def app(scope, receive, send):
    global _core_app, _browser_opened
    _ensure_logging_configured()
    if _core_app is None:
        from .core import app as core_app, ensure_app_initialized
        ensure_app_initialized()
        _core_app = core_app
    async def wrapped_send(message):
        global _browser_opened
        if (
            scope["type"] == "lifespan"
            and message.get("type") == "lifespan.startup.complete"
            and (browser_url := os.environ.get("VYASA_BROWSER_URL"))
            and not _browser_opened
        ):
            _browser_opened = True
            if _claim_browser_open(browser_url):
                threading.Timer(0.1, lambda: webbrowser.open(browser_url)).start()
                print(f"Opening browser at: {browser_url}")
        await send(message)
    await _core_app(scope, receive, wrapped_send)

def _get_vyasa_version():
    try:
        return pkg_version("vyasa")
    except PackageNotFoundError:
        init_file = Path(__file__).with_name("__init__.py")
        try:
            for line in init_file.read_text(encoding="utf-8").splitlines():
                if line.startswith("__version__"):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            pass
        return "unknown"

def build_command():
    """CLI entry point for vyasa build command"""
    import argparse
    from .build import build_static_site
    
    parser = argparse.ArgumentParser(description='Build static site from markdown files')
    parser.add_argument('directory', nargs='?', help='Path to markdown files directory')
    parser.add_argument('-o', '--output', help='Output directory (default: ./dist)', default='dist')
    parser.add_argument('--show-hidden', action='store_true', help='Include hidden files and folders in listings')
    parser.add_argument('--feedback', action='store_true', help='Enable the feedback extension')
    parser.add_argument('--kg-defaults', help='Site-wide KG style defaults, e.g. "node_look=outline edge_path=orthogonal" (overrides .vyasa and env)')
    
    args = parser.parse_args(sys.argv[2:])  # Skip 'vyasa' and 'build'
    if args.show_hidden:
        os.environ['VYASA_SHOW_HIDDEN'] = 'true'
    if args.feedback:
        os.environ['VYASA_FEEDBACK_CLI'] = 'true'
    if args.kg_defaults:
        os.environ['VYASA_KG_DEFAULTS_CLI'] = args.kg_defaults
    
    try:
        build_static_site(input_dir=args.directory, output_dir=args.output)
        return 0
    except Exception as e:
        print(f"Error building static site: {e}", file=sys.stderr)
        import traceback
        traceback.print_exc()
        return 1

def _launchd_socket(name: str) -> int:
    """Acquire exactly one listening descriptor from launchd."""
    import ctypes

    if sys.platform != "darwin":
        raise RuntimeError("--launchd-socket requires macOS")
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    descriptors = ctypes.POINTER(ctypes.c_int)()
    count = ctypes.c_size_t()
    lib.launch_activate_socket.argtypes = [ctypes.c_char_p, ctypes.POINTER(type(descriptors)), ctypes.POINTER(ctypes.c_size_t)]
    lib.launch_activate_socket.restype = ctypes.c_int
    lib.free.argtypes = [ctypes.c_void_p]
    lib.free.restype = None
    error = lib.launch_activate_socket(name.encode(), ctypes.byref(descriptors), ctypes.byref(count))
    if error:
        raise OSError(error, os.strerror(error), name)
    try:
        if count.value != 1:
            for index in range(count.value):
                os.close(descriptors[index])
            raise RuntimeError("Configure exactly one IPv4 or IPv6 launchd socket")
        return descriptors[0]
    finally:
        lib.free(descriptors)


def cli() -> None:
    """CLI entry point for vyasa command
    
    Usage:
        vyasa [directory]                    # Run locally on 127.0.0.1:5001
        vyasa [directory] --host 0.0.0.0     # Run on all interfaces
        vyasa build [directory]              # Build static site
        vyasa build [directory] -o output    # Build to custom output directory
        
    Environment variables:
        VYASA_ROOT: Path to markdown files
        VYASA_HOST: Server host (default: 127.0.0.1)
        VYASA_PORT: Server port (default: 5001)
        VYASA_RELOAD_SOURCE: Restart server when Vyasa source changes
        
    Configuration file:
        Create a .vyasa file (TOML format) in your blog directory
    """
    import uvicorn
    import argparse

    if "--version" in sys.argv[1:] or "-V" in sys.argv[1:]:
        print(_get_vyasa_version())
        return
    
    # Check if first argument is 'build'
    if len(sys.argv) > 1 and sys.argv[1] == 'build':
        sys.exit(build_command())
    if len(sys.argv) > 1 and sys.argv[1] == 'feedback':
        from .extensions_builtin.feedback.cli import feedback_command

        sys.exit(feedback_command(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == 'kg-query':
        from .extensions_builtin.tasks.query import query_command

        sys.exit(query_command(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == 'hash-password':
        from .auth.unlock import hash_password_command
        sys.exit(hash_password_command(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == 'sections':
        from .sections import sections_command

        sys.exit(sections_command(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == 'notebook-kg':
        from .notebook_kg import notebook_kg_command

        sys.exit(notebook_kg_command(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == 'sql-kg':
        from .sql_kg import sql_kg_command

        sys.exit(sql_kg_command(sys.argv[2:]))
    
    parser = argparse.ArgumentParser(description='Run Vyasa server')
    parser.add_argument('directory', nargs='?', help='Path to markdown files directory')
    parser.add_argument('--host', help='Server host (default: 127.0.0.1, use 0.0.0.0 for all interfaces)')
    parser.add_argument('--port', type=int, help='Server port (default: 5001)')
    parser.add_argument('--launchd-socket', help='Use a named socket from the LaunchAgent Sockets dictionary')
    parser.add_argument('--no-browser', action='store_true', help='Do not open the site in a browser')
    parser.add_argument('--user', help='Login username (overrides config/env)')
    parser.add_argument('--password', help='Login password (overrides config/env)')
    parser.add_argument('--show-hidden', action='store_true', help='Include hidden files and folders in listings')
    parser.add_argument('--no-browser-reload', action='store_true', help='Disable browser reload on content file changes (on by default)')
    parser.add_argument('--reload-source', action='store_true', help='Restart the server and reload connected browsers when Vyasa source files change')
    parser.add_argument('--theme-debug', action='store_true', help='Show runtime theme preset switcher for debugging')
    parser.add_argument('--log-file', action='store_true', help='Write DEBUG logs to vyasa.log')
    parser.add_argument('--feedback', action='store_true', help='Enable the feedback extension')
    parser.add_argument('--edit', action='store_true', help='Let documents be edited from the reading view (off by default)')
    parser.add_argument('--folder-zip', action='store_true', help='Show a zip download beside sidebar folders (off by default)')
    parser.add_argument('--kg-defaults', help='Site-wide KG style defaults, e.g. "node_look=outline edge_path=orthogonal" (overrides .vyasa and env)')
    parser.add_argument('--base-config', help='A .vyasa-format file of settings, theme and stylesheets that every page starts from; a .vyasa in the root overrides it')
    parser.add_argument('--unlisted-root', action='append', default=[], metavar='DIR',
                        help='A folder links and previews may reach but navigation never lists (repeatable)')
    
    args = parser.parse_args()
    if args.base_config:
        os.environ['VYASA_BASE_CONFIG'] = str(Path(args.base_config).expanduser().resolve())
    if args.unlisted_root:
        os.environ['VYASA_UNLISTED_ROOTS'] = ",".join(str(Path(item).expanduser().resolve()) for item in args.unlisted_root)
    if args.feedback:
        os.environ['VYASA_FEEDBACK_CLI'] = 'true'
    if args.kg_defaults:
        os.environ['VYASA_KG_DEFAULTS_CLI'] = args.kg_defaults
    if args.edit:
        os.environ['VYASA_DOCUMENT_EDIT'] = 'true'
    if args.folder_zip:
        os.environ['VYASA_FOLDER_ZIP'] = 'true'
    
    # Set root folder from arguments or environment
    if args.directory:
        root = Path(args.directory).resolve()
        if not root.exists():
            print(f"Error: Directory {root} does not exist")
            sys.exit(1)
        os.environ['VYASA_ROOT'] = str(root)
        os.environ['VYASA_CLI_ROOT'] = str(root)
    else:
        os.environ.pop('VYASA_CLI_ROOT', None)
    theme_debug_enabled = args.theme_debug or str(os.environ.get('VYASA_THEME_DEBUG', '')).strip().lower() in {'true', '1', 'yes', 'on'}
    if theme_debug_enabled:
        os.environ['VYASA_THEME_DEBUG'] = 'true'
        root = Path(os.environ.get('VYASA_ROOT') or Path.cwd()).resolve()
        os.environ['VYASA_THEME_PRESET'] = theme_preset_for_working_directory(root)
    
    # Initialize config after CLI/env overrides are in place.
    config = reload_config()
    refresh_extension_runtime(config.get_extensions_config())
    
    # Get host and port from arguments, config, or use defaults
    host = args.host or config.get_host()
    port = args.port or config.get_port()
    source_reload_enabled = bool(args.reload_source or config.get_source_reload_enabled())
    if source_reload_enabled:
        os.environ['VYASA_RELOAD'] = 'true'
    else:
        os.environ.pop('VYASA_RELOAD', None)

    # Set login credentials from CLI if provided
    if args.user:
        os.environ['VYASA_USER'] = args.user
    if args.password:
        os.environ['VYASA_PASSWORD'] = args.password
    if args.show_hidden:
        os.environ['VYASA_SHOW_HIDDEN'] = 'true'
        config = reload_config()
        refresh_extension_runtime(config.get_extensions_config())
    os.environ['VYASA_BROWSER_RELOAD'] = 'true' if source_reload_enabled else ('false' if args.no_browser_reload else 'true')
    config = reload_config()
    refresh_extension_runtime(config.get_extensions_config())
    if args.log_file:
        os.environ['VYASA_LOG_FILE'] = 'true'
        config = reload_config()
        refresh_extension_runtime(config.get_extensions_config())

    print("Starting Vyasa server...")
    print(f"Blog root: {config.get_root_folder()}")
    print(f"Blog title: {config.get_blog_title()}")
    print(f"Serving at: http://{host}:{port}")
    print(f"Browser reload enabled: {config.get_browser_reload_enabled()}")
    print(f"Source reload enabled: {source_reload_enabled}")
    if host == '0.0.0.0':
        print(f"Server accessible from network at: http://<your-ip>:{port}")

    global _browser_url, _browser_opened
    browser_host = '127.0.0.1' if host == '0.0.0.0' else host
    _browser_url = None if args.no_browser else f"http://{browser_host}:{port}"
    if _browser_url:
        os.environ['VYASA_BROWSER_URL'] = _browser_url
        sentinel = Path(tempfile.gettempdir()) / f"vyasa-browser-{os.getpid()}-{port}.opened"
        try:
            sentinel.unlink()
        except FileNotFoundError:
            pass
        os.environ['VYASA_BROWSER_SENTINEL'] = str(sentinel)
    else:
        os.environ.pop('VYASA_BROWSER_URL', None)
        os.environ.pop('VYASA_BROWSER_SENTINEL', None)
    _browser_opened = False
    
    source_root = Path(__file__).resolve().parent
    reload_includes = ["*.py", "*.js", "*.css"]
    _ensure_logging_configured()
    # Force-close lingering connections (e.g. the live-reload SSE stream) after
    # a few seconds so shutdown doesn't hang on graceful shutdown.
    socket_fd = _launchd_socket(args.launchd_socket) if args.launchd_socket else None
    try:
        uvicorn.run(
            "vyasa.main:app",
            fd=socket_fd,
            host=host,
            port=port,
            log_config=None,
            timeout_graceful_shutdown=3,
            reload=source_reload_enabled,
            reload_dirs=[str(source_root)] if source_reload_enabled else None,
            reload_includes=reload_includes if source_reload_enabled else None,
        )
    finally:
        if socket_fd is not None:
            os.close(socket_fd)
        os.environ.pop('VYASA_CLI_ROOT', None)

if __name__ == "__main__":
    cli()
