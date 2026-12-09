"""Headhunter's permanent configuration, in a small SQLite database.

Every console Headhunter has been set up with is remembered, with its Dante card,
names and buttons. Which console is master and which consoles are slave consoles is kept
separately, as a history of arrangements; the newest is the one in use. An arrangement
has at most one master console and any number of slave consoles. MAC addresses are the
identity; console and Dante names are refreshed from the network on every
discovery, and the display name only changes when the user changes it. IP addresses
are never stored. Session state (trim snapshots, gain mode, and so on) never goes here.
"""

import os
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from headhunter import network
from headhunter.discovery import DiscoveredConsole, DiscoveredDanteDevice

DISPLAY_NAME_MAX = 7
SCHEMA_VERSION = 9
GPIO_COUNT = 4

MASTER = "MASTER"
SLAVE = "SLAVE"
ROLES = (MASTER, SLAVE)

# Version 7's consoles, where every console had a Dante card. Kept for upgrading.
CONSOLES_TABLE_V7 = f"""
    console_mac    TEXT PRIMARY KEY,
    console_name   TEXT NOT NULL,
    console_model  TEXT NOT NULL,
    console_serial TEXT NOT NULL,
    dante_mac      TEXT NOT NULL UNIQUE,
    dante_name     TEXT NOT NULL,
    display_name   TEXT NOT NULL UNIQUE
        CHECK (length(display_name) BETWEEN 1 AND {DISPLAY_NAME_MAX}),
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    gain_gpio      INTEGER CHECK (gain_gpio BETWEEN 1 AND {GPIO_COUNT}),
    phantom_gpio   INTEGER CHECK (phantom_gpio BETWEEN 1 AND {GPIO_COUNT})
"""

# Every remembered console. A console reached only over AES50 has no Dante card.
CONSOLES_TABLE = f"""
    console_mac    TEXT PRIMARY KEY,
    console_name   TEXT NOT NULL,
    console_model  TEXT NOT NULL,
    console_serial TEXT NOT NULL,
    dante_mac      TEXT UNIQUE,
    dante_name     TEXT,
    display_name   TEXT NOT NULL UNIQUE
        CHECK (length(display_name) BETWEEN 1 AND {DISPLAY_NAME_MAX}),
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    gain_gpio      INTEGER CHECK (gain_gpio BETWEEN 1 AND {GPIO_COUNT}),
    phantom_gpio   INTEGER CHECK (phantom_gpio BETWEEN 1 AND {GPIO_COUNT})
"""

# Version 6's arrangements: one FOH console and one stage console per row. Kept for upgrading.
ARRANGEMENTS_TABLE_V6 = """
CREATE TABLE arrangements (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    foh_mac    TEXT REFERENCES consoles (console_mac) ON DELETE SET NULL,
    stage_mac  TEXT REFERENCES consoles (console_mac) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    CHECK (foh_mac IS NULL OR stage_mac IS NULL OR foh_mac != stage_mac)
)
"""

# Version 7's arrangements, before FOH and stage became master and slave. Kept for upgrading.
ARRANGEMENTS_TABLE_V7 = """
CREATE TABLE arrangements (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    foh_mac    TEXT REFERENCES consoles (console_mac) ON DELETE SET NULL,
    created_at TEXT NOT NULL
)
"""
ARRANGEMENT_STAGES_TABLE_V7 = """
CREATE TABLE arrangement_stages (
    arrangement_id INTEGER NOT NULL REFERENCES arrangements (id) ON DELETE CASCADE,
    console_mac    TEXT NOT NULL REFERENCES consoles (console_mac) ON DELETE CASCADE,
    position       INTEGER NOT NULL,
    PRIMARY KEY (arrangement_id, console_mac)
)
"""

# Which console is the master, and which consoles are slaves. Each change adds an
# arrangement; the newest is in use.
ARRANGEMENTS_TABLE = """
CREATE TABLE arrangements (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    master_mac TEXT REFERENCES consoles (console_mac) ON DELETE SET NULL,
    created_at TEXT NOT NULL
)
"""
ARRANGEMENT_SLAVES_TABLE = """
CREATE TABLE arrangement_slaves (
    arrangement_id INTEGER NOT NULL REFERENCES arrangements (id) ON DELETE CASCADE,
    console_mac    TEXT NOT NULL REFERENCES consoles (console_mac) ON DELETE CASCADE,
    position       INTEGER NOT NULL,
    PRIMARY KEY (arrangement_id, console_mac)
)
"""

SCHEMA = f"""
CREATE TABLE consoles ({CONSOLES_TABLE});
CREATE UNIQUE INDEX consoles_display_name_nocase ON consoles (display_name COLLATE NOCASE);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
{ARRANGEMENTS_TABLE};
{ARRANGEMENT_SLAVES_TABLE};
"""
_NOW_SQL = "strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')"

# Upgrades from each older schema version to the next
MIGRATIONS = {
    1: [
        f"ALTER TABLE consoles ADD COLUMN role TEXT NOT NULL DEFAULT 'STAGE' "
        f"CHECK (role IN ('FOH', 'STAGE'))",
    ],
    2: [
        f"ALTER TABLE consoles ADD COLUMN gain_gpio INTEGER CHECK (gain_gpio BETWEEN 1 AND {GPIO_COUNT})",
        f"ALTER TABLE consoles ADD COLUMN phantom_gpio INTEGER CHECK (phantom_gpio BETWEEN 1 AND {GPIO_COUNT})",
    ],
    # Display names are looked up ignoring case, so they must be unique ignoring case too
    3: ["CREATE UNIQUE INDEX consoles_display_name_nocase ON consoles (display_name COLLATE NOCASE)"],
    4: ["CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)"],
    # Roles move out of consoles into a history of arrangements, starting with the current roles
    5: [
        f"CREATE TABLE consoles_new ({CONSOLES_TABLE_V7})",
        "INSERT INTO consoles_new SELECT console_mac, console_name, console_model, console_serial, dante_mac, "
        "dante_name, display_name, created_at, updated_at, gain_gpio, phantom_gpio FROM consoles",
        ARRANGEMENTS_TABLE_V6,
        f"INSERT INTO arrangements (foh_mac, stage_mac, created_at) SELECT "
        f"(SELECT console_mac FROM consoles WHERE role = 'FOH' ORDER BY display_name LIMIT 1), "
        f"(SELECT console_mac FROM consoles WHERE role = 'STAGE' ORDER BY display_name LIMIT 1), "
        f"{_NOW_SQL} WHERE EXISTS (SELECT 1 FROM consoles)",
        "DROP TABLE consoles",
        "ALTER TABLE consoles_new RENAME TO consoles",
        "CREATE UNIQUE INDEX consoles_display_name_nocase ON consoles (display_name COLLATE NOCASE)",
    ],
    # An arrangement can have any number of stage consoles, kept in their own table
    6: [
        ARRANGEMENTS_TABLE_V7.replace("TABLE arrangements", "TABLE arrangements_new"),
        "INSERT INTO arrangements_new (id, foh_mac, created_at) SELECT id, foh_mac, created_at FROM arrangements",
        "CREATE TABLE stages_v6 AS SELECT id AS arrangement_id, stage_mac AS console_mac FROM arrangements "
        "WHERE stage_mac IS NOT NULL",
        "DROP TABLE arrangements",
        "ALTER TABLE arrangements_new RENAME TO arrangements",
        ARRANGEMENT_STAGES_TABLE_V7,
        "INSERT INTO arrangement_stages (arrangement_id, console_mac, position) "
        "SELECT arrangement_id, console_mac, 0 FROM stages_v6",
        "DROP TABLE stages_v6",
    ],
    # FOH and stage become master and slave
    7: [
        "ALTER TABLE arrangements RENAME COLUMN foh_mac TO master_mac",
        "ALTER TABLE arrangement_stages RENAME TO arrangement_slaves",
    ],
    # A console's Dante card becomes optional
    8: [
        f"CREATE TABLE consoles_new ({CONSOLES_TABLE})",
        "INSERT INTO consoles_new SELECT console_mac, console_name, console_model, console_serial, dante_mac, "
        "dante_name, display_name, created_at, updated_at, gain_gpio, phantom_gpio FROM consoles",
        "DROP TABLE consoles",
        "ALTER TABLE consoles_new RENAME TO consoles",
        "CREATE UNIQUE INDEX consoles_display_name_nocase ON consoles (display_name COLLATE NOCASE)",
    ],
}


@dataclass(frozen=True)
class Settings:
    """Headhunter's own settings. Command-line options override them for a single run."""

    write_names: bool = False
    write_gain: bool = False
    restore_after: float = 2.0  # Seconds the trim knob must be still before trim is restored
    stats_minutes: float = 0.0  # 0 means off
    web_port: int = 8048
    web_name: str = "headhunter"  # The page is advertised as <web_name>.local
    dante_interface: str = ""  # Empty until chosen
    mgmt_interface: str = ""
    web_interfaces: str | list[str] = "all"  # "all" (every interface but the Dante one) or a list of names
    netaudio_socket: str = ""  # brcook-netaudio's socket; empty for /run/brcook-netaudio/api.sock
    netaudio_ui_port: int = 8743  # Where netaudio's web UI is served, behind the login
    web_password: str = field(default="", repr=False)  # A scrypt hash, set with headhunter password
    dante_no_gateway: bool = True  # Keep the Dante interface from being a default route
    web_https: bool = True  # Serve the web page over HTTPS
    follow_virgil: bool = False  # Use Virgil's interfaces, and leave DHCP and the default route to Virgil


def _parse_bool(text: str) -> bool:
    lowered = text.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"{text!r} is not on or off")


def _parse_seconds(text: str) -> float:
    value = float(text)
    if not 0.2 <= value <= 30:
        raise ValueError("must be between 0.2 and 30 seconds")
    return value


def _parse_minutes(text: str) -> float:
    value = float(text)
    if value < 0:
        raise ValueError("cannot be negative")
    return value


def _parse_port(text: str) -> int:
    value = int(text)
    if not 1024 <= value <= 65535:
        raise ValueError("must be between 1024 and 65535")
    return value


def _parse_socket(text: str) -> str:
    path = text.strip()
    if path and not (path.startswith("/") and len(path.encode()) < 108):
        raise ValueError("must be an absolute path, shorter than 108 bytes, or empty for the default")
    return path


def _parse_host_name(text: str) -> str:
    name = text.strip().lower()
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", name):
        raise ValueError("must be letters, digits and hyphens, not starting or ending with a hyphen")
    return name


# Setting name -> how its stored text is checked and turned into a value
SETTING_PARSERS = {
    "write_names": _parse_bool,
    "write_gain": _parse_bool,
    "restore_after": _parse_seconds,
    "stats_minutes": _parse_minutes,
    "web_port": _parse_port,
    "web_name": _parse_host_name,
    "dante_interface": network.parse_interface,
    "mgmt_interface": network.parse_interface,
    "web_interfaces": network.parse_web_interfaces,
    "netaudio_socket": _parse_socket,
    "netaudio_ui_port": _parse_port,
    "dante_no_gateway": _parse_bool,
    "web_https": _parse_bool,
    "follow_virgil": _parse_bool,
}


def default_path() -> Path:
    """The database location, following the XDG base directory convention."""
    data_home = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(data_home) / "headhunter" / "headhunter.db"


def clean_display_name(name: str) -> str:
    """Strip whitespace and truncate to the maximum display name length."""
    cleaned = name.strip()[:DISPLAY_NAME_MAX]
    if not cleaned:
        raise ValueError("Display name cannot be empty")
    return cleaned


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Pairing:
    """A console paired with its Dante card."""

    console_mac: str
    console_name: str
    console_model: str
    console_serial: str
    dante_mac: str | None  # None for a console with no Dante card
    dante_name: str | None
    display_name: str
    role: str | None = SLAVE  # From the current arrangement; None for a console not in it
    gain_gpio: int | None = None  # The master console's gain mode button
    phantom_gpio: int | None = None  # The master console's phantom power button

    @property
    def is_master(self) -> bool:
        return self.role == MASTER


class Store:
    """The pairing database."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.path)
        self._db.row_factory = sqlite3.Row
        self._migrate()
        self._db.execute("PRAGMA foreign_keys = ON")

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _migrate(self) -> None:
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            with self._db:
                self._db.executescript(SCHEMA)
                self._db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            return
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"{self.path} has schema version {version}, which is newer than "
                f"this Headhunter ({SCHEMA_VERSION}); please update Headhunter"
            )
        while version < SCHEMA_VERSION:
            with self._db:
                for statement in MIGRATIONS[version]:
                    self._db.execute(statement)
                version += 1
                self._db.execute(f"PRAGMA user_version = {version}")

    def data_version(self) -> int:
        """A number that changes whenever another connection changes the database."""
        return self._db.execute("PRAGMA data_version").fetchone()[0]

    def settings(self) -> Settings:
        """Every setting, with defaults for any never set."""
        values = {}
        for key, text in self._db.execute("SELECT key, value FROM settings"):
            if key == "web_password":
                values[key] = text
            elif key in SETTING_PARSERS:
                try:
                    values[key] = SETTING_PARSERS[key](text)
                except ValueError:
                    pass  # A bad stored value falls back to the default
        return Settings(**values)

    def set_web_password(self, password_hash: str | None) -> None:
        """Set the web page's password hash, or clear it with None. headhunter settings never shows it."""
        with self._db:
            if password_hash:
                self._db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('web_password', ?)",
                                 (password_hash,))
            else:
                self._db.execute("DELETE FROM settings WHERE key = 'web_password'")

    def set_setting(self, key: str, text: str) -> None:
        """Change a setting; raises ValueError for unknown settings or bad values."""
        if key not in SETTING_PARSERS:
            raise ValueError(f"Unknown setting {key!r}; settings are {', '.join(SETTING_PARSERS)}")
        try:
            value = SETTING_PARSERS[key](text)
        except ValueError as error:
            raise ValueError(f"{key}: {error}") from None
        if isinstance(value, bool):
            stored = "on" if value else "off"
        elif isinstance(value, list):
            stored = ",".join(value)
        else:
            stored = str(value)
        with self._db:
            self._db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, stored))

    # --- Consoles -----------------------------------------------------------------------------

    def consoles(self) -> list[Pairing]:
        """Every console Headhunter remembers, with its role in the current arrangement, if any."""
        roles = self._roles()
        rows = self._db.execute("SELECT * FROM consoles ORDER BY display_name").fetchall()
        return [_to_pairing(row, roles.get(row["console_mac"])) for row in rows]

    def pairings(self) -> list[Pairing]:
        """The consoles in the current arrangement: the ones Headhunter runs with."""
        return [p for p in self.consoles() if p.role is not None]

    def by_console_mac(self, mac: str) -> Pairing | None:
        return next((p for p in self.consoles() if p.console_mac == mac), None)

    def by_dante_mac(self, mac: str) -> Pairing | None:
        return next((p for p in self.consoles() if p.dante_mac == mac), None)

    # --- Arrangements --------------------------------------------------------------------------

    def arrangement(self) -> tuple[str | None, list[str]]:
        """The current arrangement: the master console's MAC, and the slave consoles' MACs in order."""
        row = self._db.execute("SELECT id, master_mac FROM arrangements ORDER BY id DESC LIMIT 1").fetchone()
        return (row["master_mac"], self._slaves(row["id"])) if row else (None, [])

    def _slaves(self, arrangement_id: int) -> list[str]:
        rows = self._db.execute(
            "SELECT console_mac FROM arrangement_slaves WHERE arrangement_id = ? ORDER BY position",
            (arrangement_id,),
        ).fetchall()
        return [row["console_mac"] for row in rows]

    def _roles(self) -> dict[str, str]:
        master, slaves = self.arrangement()
        roles = {mac: SLAVE for mac in slaves}
        if master:
            roles[master] = MASTER
        return roles

    def arrange(self, master_mac: str | None, slave_macs: list[str] | tuple[str, ...] = ()) -> bool:
        """Make this the current arrangement. Returns False if it already was."""
        slave_macs = list(slave_macs)
        if len(set(slave_macs)) != len(slave_macs):
            raise ValueError("A console can only be listed once as a slave console")
        if master_mac is not None and master_mac in slave_macs:
            raise ValueError("The master console cannot also be a slave console")
        for mac in [master_mac, *slave_macs]:
            if mac is not None and self._db.execute(
                "SELECT 1 FROM consoles WHERE console_mac = ?", (mac,)
            ).fetchone() is None:
                raise ValueError(f"No console with MAC address {mac}")
        if (master_mac, slave_macs) == self.arrangement():
            return False
        with self._db:
            cursor = self._db.execute(
                "INSERT INTO arrangements (master_mac, created_at) VALUES (?, ?)", (master_mac, _now())
            )
            self._db.executemany(
                "INSERT INTO arrangement_slaves (arrangement_id, console_mac, position) VALUES (?, ?, ?)",
                [(cursor.lastrowid, mac, position) for position, mac in enumerate(slave_macs)],
            )
        return True

    def history(self, limit: int = 50) -> list[dict]:
        """Past arrangements, newest first."""
        names = {p.console_mac: p.display_name for p in self.consoles()}
        rows = self._db.execute(
            "SELECT * FROM arrangements ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [
            {
                "id": row["id"],
                "created_at": row["created_at"],
                "master": names.get(row["master_mac"]),
                "slaves": [names[mac] for mac in self._slaves(row["id"]) if mac in names],
                "current": index == 0,
            }
            for index, row in enumerate(rows)
        ]

    def use_arrangement(self, arrangement_id: int) -> bool:
        """Make a past arrangement the current one again. Returns False if it already was."""
        row = self._db.execute(
            "SELECT master_mac FROM arrangements WHERE id = ?", (arrangement_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"No arrangement {arrangement_id}")
        return self.arrange(row["master_mac"], self._slaves(arrangement_id))

    def add(
        self,
        console: DiscoveredConsole,
        dante: DiscoveredDanteDevice | None,
        display_name: str,
        role: str | None = None,
    ) -> Pairing:
        """Remember a console with its Dante card, if it has one, optionally putting it in the
        current arrangement.

        Raises ValueError if either is missing a MAC address, either is already
        paired, or the display name is already taken.
        """
        if not console.mac or (dante is not None and not dante.mac):
            raise ValueError("Both the console and the Dante card need a MAC address")
        display_name = clean_display_name(display_name)
        if role is not None and role not in ROLES:
            raise ValueError(f"Role must be one of {', '.join(ROLES)}")
        now = _now()
        try:
            with self._db:
                self._db.execute(
                    "INSERT INTO consoles (console_mac, console_name, console_model, "
                    "console_serial, dante_mac, dante_name, display_name, created_at, "
                    "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        console.mac,
                        console.name,
                        console.model,
                        console.serial,
                        dante.mac if dante else None,
                        dante.name if dante else None,
                        display_name,
                        now,
                        now,
                    ),
                )
        except sqlite3.IntegrityError as error:
            raise ValueError(f"Could not pair: {error}") from error
        if role is not None:
            self.set_role(console.mac, role)
        return self.by_console_mac(console.mac)

    def remember(self, console: DiscoveredConsole, dante: DiscoveredDanteDevice | None, display_name: str) -> Pairing:
        """Add a console with its Dante card, if it has one, and display name, or update a
        remembered console's.

        The console's buttons and its place in the arrangement are kept. Raises ValueError
        if the Dante card or the display name belongs to another remembered console.
        """
        if not console.mac or (dante is not None and not dante.mac):
            raise ValueError("Both the console and the Dante card need a MAC address")
        display_name = clean_display_name(display_name)
        for other in self.consoles():
            if other.console_mac == console.mac:
                continue
            if dante is not None and other.dante_mac == dante.mac:
                raise ValueError(f"Dante card {dante.name} is already paired with {other.display_name}")
            if other.display_name.lower() == display_name.lower():
                raise ValueError(f"Another console is already called {other.display_name}")
        now = _now()
        with self._db:
            self._db.execute(
                "INSERT INTO consoles (console_mac, console_name, console_model, console_serial, dante_mac, "
                "dante_name, display_name, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (console_mac) DO UPDATE SET console_name = excluded.console_name, "
                "console_model = excluded.console_model, console_serial = excluded.console_serial, "
                "dante_mac = excluded.dante_mac, dante_name = excluded.dante_name, "
                "display_name = excluded.display_name, updated_at = excluded.updated_at",
                (console.mac, console.name, console.model, console.serial, dante.mac if dante else None,
                 dante.name if dante else None, display_name, now, now),
            )
        return self.by_console_mac(console.mac)

    def remove(self, console_mac: str) -> None:
        with self._db:
            self._db.execute("DELETE FROM consoles WHERE console_mac = ?", (console_mac,))

    def rename(self, console_mac: str, display_name: str) -> None:
        """Change a pairing's display name."""
        display_name = clean_display_name(display_name)
        try:
            with self._db:
                self._db.execute(
                    "UPDATE consoles SET display_name = ?, updated_at = ? "
                    "WHERE console_mac = ?",
                    (display_name, _now(), console_mac),
                )
        except sqlite3.IntegrityError as error:
            raise ValueError(f"Display name {display_name!r} is already taken") from error

    def set_role(self, console_mac: str, role: str | None) -> None:
        """Make a console the master console, add it to the slave consoles, or (with None) take it
        out of the arrangement. A master console made a slave console leaves the master slot empty."""
        if role is not None and role not in ROLES:
            raise ValueError(f"Role must be one of {', '.join(ROLES)}")
        master, slaves = self.arrangement()
        if master == console_mac:
            master = None
        slaves = [mac for mac in slaves if mac != console_mac]
        if role == MASTER:
            master = console_mac
        elif role == SLAVE:
            slaves.append(console_mac)
        self.arrange(master, slaves)

    def set_dante_name(self, console_mac: str, dante_name: str) -> None:
        with self._db:
            self._db.execute(
                "UPDATE consoles SET dante_name = ?, updated_at = ? WHERE console_mac = ?",
                (dante_name, _now(), console_mac),
            )

    def set_buttons(self, console_mac: str, gain_gpio: int | None, phantom_gpio: int | None) -> None:
        """Choose which GPIOs are the gain mode and phantom power buttons."""
        for gpio in (gain_gpio, phantom_gpio):
            if gpio is not None and not 1 <= gpio <= GPIO_COUNT:
                raise ValueError(f"GPIOs are numbered 1 to {GPIO_COUNT}")
        if gain_gpio is not None and gain_gpio == phantom_gpio:
            raise ValueError("Gain mode and phantom power need different buttons")
        with self._db:
            self._db.execute(
                "UPDATE consoles SET gain_gpio = ?, phantom_gpio = ?, updated_at = ? WHERE console_mac = ?",
                (gain_gpio, phantom_gpio, _now(), console_mac),
            )

    def by_display_name(self, display_name: str) -> Pairing | None:
        """Find a console by display name, ignoring case."""
        return next(
            (p for p in self.consoles() if p.display_name.lower() == display_name.lower()),
            None,
        )

    def refresh(
        self,
        consoles: list[DiscoveredConsole],
        dante_devices: list[DiscoveredDanteDevice],
    ) -> None:
        """Update stored names from what the network currently reports.

        Only rows whose names have actually changed are touched.
        """
        now = _now()
        with self._db:
            for console in consoles:
                if console.mac:
                    self._db.execute(
                        "UPDATE consoles SET console_name = ?, console_model = ?, "
                        "console_serial = ?, updated_at = ? WHERE console_mac = ? "
                        "AND (console_name, console_model, console_serial) "
                        "IS NOT (?, ?, ?)",
                        (
                            console.name,
                            console.model,
                            console.serial,
                            now,
                            console.mac,
                            console.name,
                            console.model,
                            console.serial,
                        ),
                    )
            for device in dante_devices:
                if device.mac:
                    self._db.execute(
                        "UPDATE consoles SET dante_name = ?, updated_at = ? "
                        "WHERE dante_mac = ? AND dante_name IS NOT ?",
                        (device.name, now, device.mac, device.name),
                    )


def _to_pairing(row: sqlite3.Row, role: str | None) -> Pairing:
    return Pairing(
        console_mac=row["console_mac"],
        console_name=row["console_name"],
        console_model=row["console_model"],
        console_serial=row["console_serial"],
        dante_mac=row["dante_mac"],
        dante_name=row["dante_name"],
        display_name=row["display_name"],
        role=role,
        gain_gpio=row["gain_gpio"],
        phantom_gpio=row["phantom_gpio"],
    )
