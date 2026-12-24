"""
Configuration settings for the KiCad MCP server.

This module provides platform-specific configuration for KiCad integration,
including file paths, extensions, component libraries, and operational constants.
All settings are determined at import time based on the operating system.

All configuration is accessed through the ServerConfig singleton instance.
On import, the module loads environment variables from a ``.env`` file (if present)
so that all downstream configuration reflects user overrides.

Platform Support:
    - macOS (Darwin): Full support with application bundle paths
    - Windows: Standard installation paths
    - Linux: System package paths
    - Unknown: Defaults to macOS paths for compatibility

Dependencies:
    - os: File system operations and environment variables
    - platform: Operating system detection
"""

import locale
import logging
import ntpath
import os
import platform
import re
import shutil

from kcaa.utils.atomic_io import read_text_utf8

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Platform detection
# ---------------------------------------------------------------------------

# Determine operating system for platform-specific configuration
# Returns 'Darwin' (macOS), 'Windows', 'Linux', or other
_SYSTEM = platform.system()

_WINDOWS_DRIVE_PATH = re.compile(r"^[A-Za-z]:[\\/]")
_CLI_NAMES = ("kicad-cli", "kicad-cli.exe")


def _path_module_for(path: str):
    """Return ``ntpath`` for Windows-style paths, ``os.path`` otherwise."""
    if os.name == "nt" or _WINDOWS_DRIVE_PATH.match(path):
        return ntpath
    return os.path


def _cli_paths_for_root(app_path: str) -> list[str]:
    """Return the platform's canonical kicad-cli path(s) under *app_path*."""
    module = _path_module_for(app_path)
    if _SYSTEM == "Darwin":
        return [module.join(app_path, "Contents", "MacOS", "kicad-cli")]
    return [module.join(app_path, "bin", name) for name in _CLI_NAMES]


def _existing_cli_path(directory: str) -> str | None:
    """Return the first existing kicad-cli path under *directory*, if any."""
    for candidate in _cli_paths_for_root(directory):
        if os.path.isfile(candidate):
            return candidate
    return None


def _dir_has_cli(directory: str) -> bool:
    """Return True if ``directory/bin`` contains a kicad-cli executable."""
    return _existing_cli_path(directory) is not None


def _strip_structure_suffix(path: str) -> str | None:
    """Return the install root implied by a known KiCad directory suffix."""
    module = _path_module_for(path)
    normalized: str = module.normpath(path)
    searchable = normalized.replace("\\", "/").lower()
    for marker in ("/contents/sharedsupport", "/share/kicad"):
        index = searchable.find(marker)
        if index > 0:
            return normalized[:index]
    return None


def _ancestor_with_cli(path: str, max_levels: int = 4) -> str | None:
    """Return the first ancestor (up to ``max_levels``) containing the CLI."""
    module = _path_module_for(path)
    current: str = module.normpath(path)
    if os.path.isfile(current):
        current = module.dirname(current)
    for _ in range(max_levels + 1):
        if _app_has_cli(current):
            return current
        parent = module.dirname(current)
        if not parent or parent == current:
            break
        current = parent
    return None


def _path_is_within(path: str, root: str) -> bool:
    """Return True when *path* resolves inside *root* (platform-aware)."""
    module = _path_module_for(path)
    try:
        if module is ntpath:
            check_path = os.path.realpath(path) if os.name == "nt" else path
            check_root = os.path.realpath(root) if os.name == "nt" else root
            normalized_path = ntpath.normcase(ntpath.normpath(check_path))
            normalized_root = ntpath.normcase(ntpath.normpath(check_root))
            return ntpath.commonpath([normalized_path, normalized_root]) == normalized_root
        real_root = os.path.realpath(root)
        real_path = os.path.realpath(path)
        return os.path.commonpath([real_root, real_path]) == real_root
    except (OSError, ValueError):
        return False


def _app_has_cli(app_path: str) -> bool:
    """Return True when *app_path* is a real KiCad install root.

    Merely having ``<profile>/.local/bin/kicad-cli`` as a symlink to an AppDir
    does not make ``<profile>/.local`` an install root.  Accept a root when
    its KiCad data tree (``share/kicad/footprints``) is present or when its
    CLI path really resolves inside the root.
    """
    cli = _existing_cli_path(app_path)
    if cli is None:
        return False
    default_footprints = (
        os.path.join(app_path, "Contents", "SharedSupport", "footprints")
        if _SYSTEM == "Darwin"
        else os.path.join(app_path, "share", "kicad", "footprints")
    )
    if os.path.isdir(default_footprints):
        return True
    return _path_is_within(cli, app_path)


def _root_version_variants(version: str) -> list[str]:
    """Return the version, plus ``<version>.0`` when only a major was given."""
    variants = [version]
    if "." not in version:
        variants.append(f"{version}.0")
    return variants


def _derive_app_path_from_cli() -> str | None:
    """Derive the KiCad install root from a ``kicad-cli`` on ``PATH``.

    A symlink such as ``~/.local/bin/kicad-cli -> <AppDir>/bin/kicad-cli`` is
    resolved so the AppDir root (with ``share/kicad/footprints``) is found.
    """
    seen: set[str] = set()
    for name in _CLI_NAMES:
        found = shutil.which(name)
        if not found:
            continue
        real = os.path.realpath(found)
        if real in seen:
            continue
        seen.add(real)
        root = _ancestor_with_cli(real)
        if root and _app_has_cli(root):
            return root
    return None


def _derive_app_path_from_library_dirs(version_tag: str) -> str | None:
    """
    Derive the KiCad install root from KICAD* library directory variables.

    Each configured directory is tried in order; the first one that yields a
    valid install root wins. Known suffixes (``share/kicad`` /
    ``Contents/SharedSupport``) are stripped; other layouts are walked upwards
    up to four levels. The result must contain the platform's canonical CLI.
    """
    names = (
        "KICAD_STOCK_DATA_HOME",
        f"KICAD{version_tag}_SYMBOL_DIR",
        "KICAD_SYMBOL_DIR",
        f"KICAD{version_tag}_FOOTPRINT_DIR",
        "KICAD_FOOTPRINT_DIR",
        f"KICAD{version_tag}_TEMPLATE_DIR",
        "KICAD_TEMPLATE_DIR",
    )
    try:
        for name in names:
            seed = os.environ.get(name)
            if not seed:
                continue
            expanded = os.path.expanduser(seed)
            candidate = _strip_structure_suffix(expanded)
            if candidate is None:
                candidate = _ancestor_with_cli(expanded)
            if candidate and _app_has_cli(candidate):
                return candidate
    except (OSError, ValueError):
        return None
    return None


class ServerConfig:
    """
    Server-level environment configuration for KiCad MCP.

    This class encapsulates all environment-dependent configuration including:
    - Platform-specific paths (app path, user dir, config dir)
    - Library paths (symbols, footprints, templates)
    - File extensions and constants
    - Debug/feature toggles
    - Environment variable loading from .env files

    All configuration is accessed through the module-level singleton instance.
    The class loads .env at initialization time to ensure environment variables
    are available before computing paths.
    """

    # KiCad version fallback

    # File extension mappings
    _KICAD_EXTENSIONS = {
        "project": ".kicad_pro",
        "pcb": ".kicad_pcb",
        "schematic": ".kicad_sch",
        "design_rules": ".kicad_dru",
        "worksheet": ".kicad_wks",
        "footprint": ".kicad_mod",
        "netlist": "_netlist.net",
        "kibot_config": ".kibot.yaml",
    }

    _DATA_EXTENSIONS = [
        ".csv",  # BOM or other data
        ".pos",  # Component position file
        ".net",  # Netlist files
        ".zip",  # Gerber files and other archives
        ".drl",  # Drill files
    ]

    # Default parameters for circuit creation
    _CIRCUIT_DEFAULTS = {
        "grid_spacing": 1.0,
        "component_spacing": 10.16,
        "wire_width": 6,
        "text_size": [1.27, 1.27],
        "pin_length": 2.54,
    }

    # Predefined component library mappings
    _COMMON_LIBRARIES = {
        "basic": {
            "resistor": {"library": "Device", "symbol": "R"},
            "capacitor": {"library": "Device", "symbol": "C"},
            "inductor": {"library": "Device", "symbol": "L"},
            "led": {"library": "Device", "symbol": "LED"},
            "diode": {"library": "Device", "symbol": "D"},
        },
        "power": {
            "vcc": {"library": "power", "symbol": "VCC"},
            "gnd": {"library": "power", "symbol": "GND"},
            "+5v": {"library": "power", "symbol": "+5V"},
            "+3v3": {"library": "power", "symbol": "+3V3"},
            "+12v": {"library": "power", "symbol": "+12V"},
            "-12v": {"library": "power", "symbol": "-12V"},
        },
        "connectors": {
            "conn_2pin": {"library": "Connector", "symbol": "Conn_01x02_Male"},
            "conn_4pin": {"library": "Connector_Generic", "symbol": "Conn_01x04"},
            "conn_8pin": {"library": "Connector_Generic", "symbol": "Conn_01x08"},
        },
    }

    # Suggested footprints for common components
    _DEFAULT_FOOTPRINTS = {
        "R": [
            "Resistor_SMD:R_0805_2012Metric",
            "Resistor_SMD:R_0603_1608Metric",
            "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal",
        ],
        "C": [
            "Capacitor_SMD:C_0805_2012Metric",
            "Capacitor_SMD:C_0603_1608Metric",
            "Capacitor_THT:C_Disc_D5.0mm_W2.5mm_P5.00mm",
        ],
        "LED": ["LED_SMD:LED_0805_2012Metric", "LED_THT:LED_D5.0mm"],
        "D": ["Diode_SMD:D_SOD-123", "Diode_THT:D_DO-35_SOD27_P7.62mm_Horizontal"],
    }

    # Operation timeout values in seconds
    _TIMEOUT_CONSTANTS = {
        "kicad_cli_version_check": 10.0,
        "kicad_cli_export": 30.0,
        "application_open": 10.0,
        "subprocess_default": 30.0,
    }

    # Progress percentage milestones
    _PROGRESS_CONSTANTS = {
        "start": 10,
        "detection": 20,
        "setup": 30,
        "processing": 50,
        "finishing": 70,
        "validation": 90,
        "complete": 100,
    }

    # UI display configuration
    _DISPLAY_CONSTANTS = {
        "bom_preview_limit": 20,
    }

    # Default project locations
    _DEFAULT_PROJECT_LOCATIONS = [
        "~/Documents/PCB",
        "~/PCB",
        "~/Electronics",
        "~/Projects/Electronics",
        "~/Projects/PCB",
        "~/Projects/KiCad",
    ]

    def __init__(self):
        # Load .env first to get environment variables
        self._load_dotenv()

        # Platform detection
        self._system = _SYSTEM

        # KiCad version — from KICAD_VERSION env var (.env), or detected
        # from KICAD{N}_* variables. Raises RuntimeError if undetermined.
        self._kicad_version = (
            os.environ.get("KICAD_VERSION") or self._detect_kicad_version_from_env()
        )
        if self._kicad_version is None:
            raise RuntimeError(
                "Cannot detect KiCad version. Set KICAD_VERSION in .env or ensure "
                "KICAD{N}_* environment variables are present."
            )
        self._ver_tag = self._kicad_version.split(".")[0]

        # Platform-specific paths
        self._kicad_user_dir = self._get_default_user_dir()
        self._kicad_app_path = self._resolve_app_path()
        self._kicad_python_base = self._get_python_base()

        # Search paths
        self._additional_search_paths = self._build_search_paths()

        # Library paths (normalised for cross-platform consistency)
        self._kicad_config_dir = os.path.normpath(self._resolve_config_dir())
        self._kicad_symbol_dir = os.path.normpath(self._resolve_symbol_dir())
        self._kicad_footprint_dir = os.path.normpath(self._resolve_footprint_dir())
        self._kicad_3rd_party = os.path.normpath(self._resolve_3rd_party())
        self._kicad_template_dir = os.path.normpath(self._resolve_template_dir())

        # Environment variables for subprocess injection.
        # Prefer valid os.environ values (e.g. set by KiCad) over our computed
        # defaults; a stale nonexistent footprint variable falls back to the
        # resolved installed directory instead of poisoning ${KICADn_FOOTPRINT_DIR}.
        _default_env_vars = {
            f"KICAD{self._ver_tag}_SYMBOL_DIR": self._kicad_symbol_dir,
            f"KICAD{self._ver_tag}_FOOTPRINT_DIR": self._kicad_footprint_dir,
            f"KICAD{self._ver_tag}_3RD_PARTY": self._kicad_3rd_party,
            f"KICAD{self._ver_tag}_TEMPLATE_DIR": self._kicad_template_dir,
        }
        resolved_dirs = {
            f"KICAD{self._ver_tag}_SYMBOL_DIR": self._kicad_symbol_dir,
            f"KICAD{self._ver_tag}_FOOTPRINT_DIR": self._kicad_footprint_dir,
            f"KICAD{self._ver_tag}_TEMPLATE_DIR": self._kicad_template_dir,
        }
        self._env_vars = {}
        for var, default_val in _default_env_vars.items():
            if var in resolved_dirs:
                self._env_vars[var] = resolved_dirs[var]
            else:
                self._env_vars[var] = os.environ.get(var, default_val)

    # ---------------------------------------------------------------------------
    # Version detection (static)
    # ---------------------------------------------------------------------------

    @staticmethod
    def _detect_kicad_version_from_env() -> str | None:
        """Detect KiCad version from KICAD{N}_* environment variables.

        Used as fallback when .env does not set KICAD_VERSION.
        E.g. KICAD10_SYMBOL_DIR → "10.0".
        """
        for key in os.environ:
            if key.startswith("KICAD") and "_" in key:
                major = key[5:].split("_")[0]
                if major.isdigit():
                    return f"{major}.0"
        return None

    # ---------------------------------------------------------------------------
    # .env file loading (private)
    # ---------------------------------------------------------------------------

    def _load_dotenv(self, env_file: str = ".env") -> None:
        """Load environment variables from .env file.

        Args:
            env_file: Name of the .env file to find
        """
        env_path = self._find_env_file(env_file)

        if not env_path:
            log.debug(f"No .env file found matching: {env_file}")
            return

        log.info(f"Loading .env file from: {env_path}")
        self._load_dotenv_file(env_path)

    def _load_dotenv_file(self, env_path: str) -> None:
        """Load environment variables from a specific .env file path.

        Args:
            env_path: Full path to the .env file to load
        """
        try:
            try:
                content = read_text_utf8(env_path)
            except ValueError as exc:
                # .env is a human-authored file, not a KiCad-native one:
                # tolerate a legacy locale encoding instead of refusing it.
                fallback_encoding = locale.getpreferredencoding(False)
                log.warning(
                    "Could not decode %s as UTF-8 (%s); retrying with %s",
                    env_path,
                    exc,
                    fallback_encoding,
                )
                with open(env_path, encoding=fallback_encoding) as fh:
                    content = fh.read()

            for line in content.splitlines():
                line = line.strip()

                # Skip empty lines and comments
                if not line or line.startswith("#"):
                    continue

                # Parse key-value pairs
                if "=" in line:
                    key, value = line.split("=", 1)
                    key = key.strip()
                    value = value.strip()

                    # Remove quotes if present
                    if (
                        value.startswith('"')
                        and value.endswith('"')
                        or value.startswith("'")
                        and value.endswith("'")
                    ):
                        value = value[1:-1]

                    # Expand ~ to user's home directory
                    if "~" in value:
                        value = os.path.expanduser(value)

                    # Set environment variable
                    os.environ[key] = value
                    log.debug(f"Set {key} from .env")

        except (OSError, ValueError):
            log.exception(f"Error loading .env file '{env_path}'")

    def _find_env_file(self, filename: str) -> str | None:
        """Find a .env file in the current directory.

        Args:
            filename: Name of the env file to find

        Returns:
            Path to the .env file if found, None otherwise
        """
        env_path = os.path.join(os.getcwd(), filename)
        return env_path if os.path.exists(env_path) else None

    # ---------------------------------------------------------------------------
    # Path resolution helpers (private)
    # ---------------------------------------------------------------------------

    def _get_default_user_dir(self) -> str:
        """Return the platform-specific KiCad user documents directory."""
        if self._system == "Darwin":
            return os.path.expanduser("~/Documents/KiCad")
        elif self._system == "Windows":
            return os.path.expanduser("~/Documents/KiCad")
        elif self._system == "Linux":
            return os.path.expanduser("~/KiCad")
        else:
            return os.path.expanduser("~/Documents/KiCad")

    def _resolve_app_path(self) -> str:
        """Resolve the KiCad install root from environment, derivation, or defaults."""
        env_path = os.environ.get("KICAD_APP_PATH")
        if env_path:
            path = os.path.expanduser(env_path)
        else:
            # Prefer a verified CLI symlink target (the real AppDir) over
            # roots inferred from possibly stale KICAD*_DIR variables.
            derived = _derive_app_path_from_cli() or _derive_app_path_from_library_dirs(
                self._ver_tag
            )
            if derived:
                path = derived
            elif self._system == "Darwin":
                path = "/Applications/KiCad/KiCad.app"
            elif self._system == "Windows":
                program_files = os.environ.get("ProgramFiles") or r"C:\Program Files"  # noqa: SIM112
                kicad_root = os.path.join(program_files, "KiCad")
                version = self._kicad_version or ""
                path = os.path.join(kicad_root, version)
                for variant in _root_version_variants(version):
                    candidate = os.path.join(kicad_root, variant)
                    if _app_has_cli(candidate):
                        path = candidate
                        break
            elif self._system == "Linux":
                path = "/usr"
            else:
                path = "/Applications/KiCad/KiCad.app"

        if not os.path.isdir(path):
            log.warning(
                "KiCad application path does not exist: %s. "
                "System symbol/footprint/template libraries will be unresolvable. "
                "Set KICAD_APP_PATH in your .env file to the directory containing "
                "bin/kicad-cli (e.g. C:\\Program Files\\KiCad\\10.0).",
                path,
            )

        return path

    def _get_python_base(self) -> str:
        """Return the platform-specific KiCad Python framework base path."""
        if self._system == "Darwin":
            return os.path.join(
                self._kicad_app_path, "Contents/Frameworks/Python.framework/Versions"
            )
        else:
            return ""

    def _build_search_paths(self) -> list[str]:
        """Build the list of additional search paths from environment and defaults."""
        paths = []

        # From environment variable
        env_search_paths = os.environ.get("KICAD_SEARCH_PATHS", "")
        if env_search_paths:
            for path in env_search_paths.split(","):
                expanded_path = os.path.expanduser(path.strip())
                if os.path.exists(expanded_path):
                    paths.append(expanded_path)

        # From default locations
        for location in self._DEFAULT_PROJECT_LOCATIONS:
            expanded_path = os.path.expanduser(location)
            if os.path.exists(expanded_path) and expanded_path not in paths:
                paths.append(expanded_path)

        return paths

    @staticmethod
    def _default_symbol_dir(kicad_app_path: str) -> str:
        """Return the platform-specific default KiCad system symbols directory."""
        if _SYSTEM == "Darwin":
            return os.path.join(kicad_app_path, "Contents", "SharedSupport", "symbols")
        return os.path.join(kicad_app_path, "share", "kicad", "symbols")

    @staticmethod
    def _default_footprint_dir(kicad_app_path: str) -> str:
        """Return the platform-specific default KiCad system footprints directory."""
        if _SYSTEM == "Darwin":
            return os.path.join(kicad_app_path, "Contents", "SharedSupport", "footprints")
        return os.path.join(kicad_app_path, "share", "kicad", "footprints")

    @staticmethod
    def _default_config_dir(kicad_version: str) -> str:
        """Return the platform-specific default KiCad configuration directory."""
        if _SYSTEM == "Darwin":
            return os.path.expanduser(f"~/Library/Preferences/kicad/{kicad_version}")
        elif _SYSTEM == "Windows":
            appdata = os.environ.get("APPDATA", os.path.expanduser("~"))
            return os.path.join(appdata, "kicad", kicad_version)
        else:
            xdg = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
            return os.path.join(xdg, "kicad", kicad_version)

    @staticmethod
    def _default_3rd_party(kicad_version: str) -> str:
        """Return the platform-specific default KiCad 3rd-party packages directory."""
        if _SYSTEM == "Darwin":
            return os.path.expanduser(
                f"~/Library/Application Support/kicad/{kicad_version}/3rdparty"
            )
        elif _SYSTEM == "Windows":
            appdata = os.environ.get("APPDATA", os.path.expanduser("~"))
            return os.path.join(appdata, "kicad", kicad_version, "3rdparty")
        else:
            return os.path.expanduser(f"~/.local/share/kicad/{kicad_version}/3rdparty")

    @staticmethod
    def _default_template_dir(kicad_app_path: str) -> str:
        """Return the platform-specific default KiCad templates directory."""
        if _SYSTEM == "Darwin":
            return os.path.join(kicad_app_path, "Contents", "SharedSupport", "template")
        return os.path.join(kicad_app_path, "share", "kicad", "template")

    def _resolve_config_dir(self) -> str:
        """Resolve KiCad config directory from environment or defaults."""
        env_path = os.environ.get("KICAD_CONFIG_DIR")
        if env_path:
            return os.path.expanduser(os.path.expandvars(env_path))
        return self._default_config_dir(self._kicad_version)

    def _versioned_env_candidates(self, suffix: str) -> list[str]:
        """Return expanded ``KICAD<n>_<suffix>``, ``KICAD_<suffix>`` values."""
        candidates: list[str] = []
        for name in (f"KICAD{self._ver_tag}_{suffix}", f"KICAD_{suffix}"):
            value = os.environ.get(name)
            if value:
                candidates.append(os.path.expanduser(value))
        return candidates

    def _resolve_versioned_env(self, suffix: str) -> str | None:
        """Return the preferred expanded versioned/generic env directory.

        Prefer an existing directory over a stale declaration: a stale
        ``KICAD10_FOOTPRINT_DIR`` must not shadow a valid generic
        ``KICAD_FOOTPRINT_DIR``.  If neither exists, return the first
        declared value (callers decide whether to autodetect).
        """
        candidates = self._versioned_env_candidates(suffix)
        for value in candidates:
            if os.path.isdir(value):
                return value
        return candidates[0] if candidates else None

    def _autodetect_footprint_dir(self) -> str | None:
        """Return an existing installed footprints dir from app detection."""
        roots: list[str] = []
        for root in (
            _derive_app_path_from_cli(),
            self._kicad_app_path,
            _derive_app_path_from_library_dirs(self._ver_tag),
        ):
            if root and root not in roots:
                roots.append(root)
        for name in (f"KICAD{self._ver_tag}_TEMPLATE_DIR", "KICAD_TEMPLATE_DIR"):
            template = os.environ.get(name)
            if template:
                root = _strip_structure_suffix(os.path.expanduser(template))
                if root and root not in roots:
                    roots.append(root)
        stock = os.environ.get("KICAD_STOCK_DATA_HOME")
        if stock:
            stock_fp = os.path.join(os.path.expanduser(stock), "footprints")
            if os.path.isdir(stock_fp):
                return stock_fp
        if _SYSTEM == "Darwin":
            roots.append("/Applications/KiCad/KiCad.app")
        elif _SYSTEM == "Windows":
            program_files = os.environ.get("ProgramFiles") or r"C:\Program Files"  # noqa: SIM112
            kicad_root = os.path.join(program_files, "KiCad")
            for variant in _root_version_variants(self._kicad_version or ""):
                roots.append(os.path.join(kicad_root, variant))
        elif _SYSTEM == "Linux":
            roots.append("/usr")
        for root in roots:
            candidate = self._default_footprint_dir(root)
            if os.path.isdir(candidate):
                return candidate
        return None

    def _resolve_symbol_dir(self) -> str:
        """Resolve KiCad symbol directory from environment or defaults."""
        env_path = self._resolve_versioned_env("SYMBOL_DIR")
        default = self._default_symbol_dir(self._kicad_app_path)
        if env_path:
            if os.path.isdir(env_path):
                return env_path
            return default if os.path.isdir(default) else env_path
        return default

    def _resolve_footprint_dir(self) -> str:
        """Resolve KiCad footprint directory from environment or defaults.

        A valid explicit footprint-dir override is honored. If it points at a
        missing directory while a real installed footprint tree is detectable
        (KICAD_APP_PATH, KICAD*_DIR vars, or kicad-cli on PATH), use the
        installed tree so standard ``${KICAD<n>_FOOTPRINT_DIR}`` table entries
        resolve out of the box.
        """
        candidates = self._versioned_env_candidates("FOOTPRINT_DIR")
        for candidate in candidates:
            if os.path.isdir(candidate):
                return candidate
        if candidates:
            # Stale versioned/generic overrides must not win over an
            # installed footprint tree.
            return self._autodetect_footprint_dir() or candidates[0]
        default = self._default_footprint_dir(self._kicad_app_path)
        if os.path.isdir(default) or os.environ.get("KICAD_APP_PATH"):
            return default
        return self._autodetect_footprint_dir() or default

    def _resolve_3rd_party(self) -> str:
        """Resolve KiCad 3rd-party packages directory from environment or defaults."""
        env_path = os.environ.get("KICAD_3RD_PARTY")
        if env_path:
            return os.path.expanduser(env_path)
        return self._default_3rd_party(self._kicad_version)

    def _resolve_template_dir(self) -> str:
        """Resolve KiCad template directory from environment or defaults."""
        env_path = self._resolve_versioned_env("TEMPLATE_DIR")
        default = self._default_template_dir(self._kicad_app_path)
        if env_path:
            if os.path.isdir(env_path):
                return env_path
            return default if os.path.isdir(default) else env_path
        return default

    # ---------------------------------------------------------------------------
    # Public properties
    # ---------------------------------------------------------------------------

    @property
    def system(self) -> str:
        """Operating system name (Darwin, Windows, Linux, etc.)."""
        return self._system

    @property
    def kicad_version(self) -> str:
        """KiCad version string."""
        return self._kicad_version

    @property
    def kicad_user_dir(self) -> str:
        """Path to the KiCad user documents directory."""
        return self._kicad_user_dir

    @property
    def kicad_app_path(self) -> str:
        """Path to the KiCad application installation."""
        return self._kicad_app_path

    @property
    def kicad_python_base(self) -> str:
        """Path to KiCad's Python framework base (macOS only)."""
        return self._kicad_python_base

    @property
    def additional_search_paths(self) -> list[str]:
        """List of additional project search paths."""
        return self._additional_search_paths.copy()

    @property
    def kicad_config_dir(self) -> str:
        """Path to the KiCad configuration directory (version-aware)."""
        return self._kicad_config_dir

    @property
    def kicad_symbol_dir(self) -> str:
        """Path to the KiCad symbol library directory."""
        return self._kicad_symbol_dir

    @property
    def kicad_footprint_dir(self) -> str:
        """Path to the KiCad footprint library directory."""
        return self._kicad_footprint_dir

    def is_system_library_path(self, path: str) -> bool:
        """Return True when *path* lives inside a KiCad **system** library
        directory — the symbols/footprints shipped with the application.

        User-facing library tools (create/remove/delete) must never modify
        system libraries: they are read-only reference content owned by the
        KiCad installation, not user data.  The check resolves symlinks
        (``realpath``) so it cannot be bypassed via ``/usr/share/kicad``
        aliases or symlinked user directories.
        """
        if not path:
            return False
        real = os.path.realpath(path)
        for sys_dir in (self._kicad_symbol_dir, self._kicad_footprint_dir):
            if not sys_dir:
                continue
            sys_real = os.path.realpath(sys_dir)
            if real == sys_real or real.startswith(sys_real + os.sep):
                return True
        return False

    @property
    def kicad_3rd_party(self) -> str:
        """Path to the KiCad 3rd-party packages directory."""
        return self._kicad_3rd_party

    @property
    def kicad_template_dir(self) -> str:
        """Path to the KiCad template directory."""
        return self._kicad_template_dir

    @property
    def symbol_table_file(self) -> str:
        """Path to the sym-lib-table file."""
        return os.path.join(self._kicad_config_dir, "sym-lib-table")

    @property
    def kicad_extensions(self) -> dict[str, str]:
        """KiCad file extension mappings."""
        return self._KICAD_EXTENSIONS.copy()

    @property
    def data_extensions(self) -> list[str]:
        """Data file extensions."""
        return self._DATA_EXTENSIONS.copy()

    @property
    def circuit_defaults(self) -> dict:
        """Default circuit parameters."""
        return self._CIRCUIT_DEFAULTS.copy()

    @property
    def common_libraries(self) -> dict:
        """Predefined component library mappings."""
        return self._COMMON_LIBRARIES.copy()

    @property
    def default_footprints(self) -> dict:
        """Suggested footprints for common components."""
        return self._DEFAULT_FOOTPRINTS.copy()

    @property
    def timeout_constants(self) -> dict[str, float]:
        """Operation timeout values in seconds."""
        return self._TIMEOUT_CONSTANTS.copy()

    @property
    def progress_constants(self) -> dict[str, int]:
        """Progress percentage milestones."""
        return self._PROGRESS_CONSTANTS.copy()

    @property
    def display_constants(self) -> dict[str, int]:
        """UI display configuration values."""
        return self._DISPLAY_CONSTANTS.copy()

    # ---------------------------------------------------------------------------
    # Public methods
    # ---------------------------------------------------------------------------

    def get_env_vars(self) -> dict[str, str]:
        """Get the complete environment variables dictionary for subprocesses."""
        return self._env_vars.copy()

    def get_kcaa_data_dir(self) -> str:
        """Get the kcaa data directory for storing SQLite databases and other persistent data.

        This directory is located under the KiCad config directory (version-aware):
        - Linux: ~/.config/kicad/<version>/kcaa
        - macOS: ~/Library/Preferences/kicad/<version>/kcaa
        - Windows: %APPDATA%/kicad/<version>/kcaa

        Returns:
            Path to the kcaa data directory
        """
        data_dir = os.path.join(self._kicad_config_dir, "kcaa")
        os.makedirs(data_dir, exist_ok=True)
        return data_dir

    @property
    def viz_dump_enabled(self) -> bool:
        """Whether to dump router pipeline visualization data.

        Set ``KCAA_DUMP_ROUTE_PIPELINE=1`` in ``.env`` to enable.
        """
        return os.environ.get("KCAA_DUMP_ROUTE_PIPELINE") == "1"

    def get_env_list(self, env_var: str, default: str = "") -> list[str]:
        """Get a list from a comma-separated environment variable.

        Args:
            env_var: Name of the environment variable
            default: Default value if environment variable is not set

        Returns:
            List of values
        """
        value = os.environ.get(env_var, default)
        if not value:
            return []

        items = [item.strip() for item in value.split(",")]
        return [item for item in items if item]


# ---------------------------------------------------------------------------
# Module-level vision capability
# ---------------------------------------------------------------------------


def model_supports_vision() -> bool:
    """Whether the MCP server should attach image blocks to tool results.

    The KiCad plugin is the only caller that knows the model: it passes
    ``KICAD_MCP_SUPPORTS_VISION=1|0`` when spawning the server (see
    ``server_manager._build_env``).  Absent (standalone MCP clients such
    as Claude Desktop) defaults to *True* so vision-capable clients keep
    receiving rendered images; a text-only model must set it to ``0`` to
    suppress image data at the source instead of paying the render +
    payload cost client-side stripping.
    """
    raw = os.environ.get("KICAD_MCP_SUPPORTS_VISION", "1").strip().lower()
    return raw not in ("", "0", "false", "no", "off")


def render_route_png_enabled() -> bool:
    """Whether route/evidence PNGs are rendered and returned.

    Independent kill-switch on top of :func:`model_supports_vision`.
    *Off by default* — the per-route render is the slowest part of a
    routing call, so ``KICAD_MCP_RENDER_ROUTE_PNG=0`` is the baseline
    and an explicit ``=1`` opts a vision-capable model into the rendered
    image block.  A text-only model is always off — the base capability
    check gates it.  The render toggle never changes the output *fields*
    (the JSON envelope has no ``route_png`` key either way); it only
    decides whether an image content block is attached to the tool
    result.
    """
    if not model_supports_vision():
        return False
    raw = os.environ.get("KICAD_MCP_RENDER_ROUTE_PNG", "0").strip().lower()
    return raw in ("1", "true", "yes", "on")


def route_frame_budget() -> int:
    """Per-call cap on image frames attached to one routing-tool result.

    ``KICAD_MCP_ROUTE_FRAME_BUDGET`` (default ``1``): a single
    ``pcb_route_pad_to_pad`` call produces at most one frame today — the
    routed route PNG or the failure evidence, never both — so the budget
    in effect is ``min(parsed, 1)``; ``0`` suppresses the image block
    entirely (text envelope only).  Session- or loop-level frame counting
    would require state on the plugin side: the MCP server tools are
    stateless single calls, so the per-call cap + the envelope's
    ``frame_budget`` report is the accounting this side can truthfully
    provide.  Non-numeric or negative values fall back to the default.
    """
    raw = os.environ.get("KICAD_MCP_ROUTE_FRAME_BUDGET", "1").strip()
    try:
        budget = int(raw)
    except ValueError:
        return 1
    return max(0, min(budget, 1))


# ---------------------------------------------------------------------------
# Module-level singleton instance
# ---------------------------------------------------------------------------

# Create the singleton instance at module import time
# This ensures .env is loaded and all configuration is available
config = ServerConfig()
