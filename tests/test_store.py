"""The pairing database."""

import sqlite3

import pytest

from headhunter.discovery import DiscoveredConsole, DiscoveredDanteDevice
from headhunter.store import MASTER, SLAVE, Store

RACK = DiscoveredConsole("10.0.0.2", "My-WingRCK", "wing-rack", "S1", "3.1.1", "00:00:00:00:00:01")
COMPACT = DiscoveredConsole("10.0.0.3", "My-WingCCT", "wing-compact", "S2", "3.1.2", "00:00:00:00:00:02")
RACK_CARD = DiscoveredDanteDevice("WingRack", "10.0.0.12", "00:1d:c1:00:00:01", "wing64 B")
COMPACT_CARD = DiscoveredDanteDevice("WingCompact", "10.0.0.13", "00:1d:c1:00:00:02", "wing64 B")


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "headhunter.db") as store:
        yield store


def test_pairings_are_stored(store):
    store.add(RACK, RACK_CARD, "RACK", SLAVE)
    store.add(COMPACT, COMPACT_CARD, "COMPACT", MASTER)
    assert [(p.display_name, p.role) for p in store.pairings()] == [("COMPACT", MASTER), ("RACK", SLAVE)]


def test_long_display_names_are_truncated(store):
    assert store.add(RACK, RACK_CARD, "MONITORS").display_name == "MONITOR"


@pytest.mark.parametrize(
    "console, card, name",
    [
        (COMPACT, RACK_CARD, "OTHER"),  # Card already paired
        (RACK, COMPACT_CARD, "OTHER"),  # Console already paired
        (COMPACT, COMPACT_CARD, "RACK"),  # Display name taken
    ],
)
def test_duplicates_are_refused(store, console, card, name):
    store.add(RACK, RACK_CARD, "RACK")
    with pytest.raises(ValueError):
        store.add(console, card, name)


def test_names_are_refreshed_but_display_names_are_kept(store):
    store.add(RACK, RACK_CARD, "RACK")
    renamed_console = DiscoveredConsole("x", "Renamed-Rack", "wing-rack", "S1", "3.1.2", RACK.mac)
    renamed_card = DiscoveredDanteDevice("NewDanteName", "x", RACK_CARD.mac, "wing64 B")
    store.refresh([renamed_console], [renamed_card])
    pairing = store.by_console_mac(RACK.mac)
    assert (pairing.console_name, pairing.dante_name, pairing.display_name) == ("Renamed-Rack", "NewDanteName", "RACK")


def test_roles(store):
    store.add(COMPACT, COMPACT_CARD, "COMPACT")
    store.set_role(COMPACT.mac, MASTER)
    assert store.by_display_name("compact").is_master
    with pytest.raises(ValueError):
        store.set_role(COMPACT.mac, "BOSS")


def test_version_1_databases_are_upgraded(tmp_path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE consoles (console_mac TEXT PRIMARY KEY, console_name TEXT NOT NULL,
            console_model TEXT NOT NULL, console_serial TEXT NOT NULL, dante_mac TEXT NOT NULL UNIQUE,
            dante_name TEXT NOT NULL, display_name TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL);
        INSERT INTO consoles VALUES ('m', 'n', 'wing-rack', 's', 'd', 'WingRack', 'RACK', 't', 't');
        PRAGMA user_version = 1;
        """
    )
    db.commit()
    db.close()
    with Store(path) as store:
        assert [(p.display_name, p.role) for p in store.pairings()] == [("RACK", SLAVE)]


def test_newer_databases_are_refused(tmp_path):
    path = tmp_path / "future.db"
    db = sqlite3.connect(path)
    db.execute("PRAGMA user_version = 99")
    db.commit()
    db.close()
    with pytest.raises(RuntimeError):
        Store(path)


def test_buttons(store):
    store.add(COMPACT, COMPACT_CARD, "COMPACT", MASTER)
    store.set_buttons(COMPACT.mac, 3, 4)
    pairing = store.by_display_name("COMPACT")
    assert (pairing.gain_gpio, pairing.phantom_gpio) == (3, 4)
    for gain, phantom in [(5, None), (3, 3), (0, 1)]:
        with pytest.raises(ValueError):
            store.set_buttons(COMPACT.mac, gain, phantom)


def test_version_2_databases_are_upgraded(tmp_path):
    path = tmp_path / "v2.db"
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE consoles (console_mac TEXT PRIMARY KEY, console_name TEXT NOT NULL,
            console_model TEXT NOT NULL, console_serial TEXT NOT NULL, dante_mac TEXT NOT NULL UNIQUE,
            dante_name TEXT NOT NULL, display_name TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'STAGE');
        INSERT INTO consoles VALUES ('m', 'n', 'wing-compact', 's', 'd', 'WingCompact', 'COMPACT', 't', 't', 'FOH');
        PRAGMA user_version = 2;
        """
    )
    db.commit()
    db.close()
    with Store(path) as store:
        pairing = store.pairings()[0]
        assert (pairing.role, pairing.gain_gpio, pairing.phantom_gpio) == (MASTER, None, None)
        store.set_buttons("m", 3, 4)


def test_display_names_are_unique_ignoring_case(store):
    store.add(RACK, RACK_CARD, "RACK")
    with pytest.raises(ValueError):
        store.add(COMPACT, COMPACT_CARD, "rack")


def test_version_3_databases_are_upgraded(tmp_path):
    path = tmp_path / "v3.db"
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE consoles (console_mac TEXT PRIMARY KEY, console_name TEXT NOT NULL,
            console_model TEXT NOT NULL, console_serial TEXT NOT NULL, dante_mac TEXT NOT NULL UNIQUE,
            dante_name TEXT NOT NULL, display_name TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'SLAVE', gain_gpio INTEGER, phantom_gpio INTEGER);
        INSERT INTO consoles VALUES ('m', 'n', 'wing-rack', 's', 'd', 'WingRack', 'RACK', 't', 't', 'SLAVE', NULL, NULL);
        PRAGMA user_version = 3;
        """
    )
    db.commit()
    db.close()
    with Store(path) as store:
        assert store.by_display_name("rack").display_name == "RACK"
        with pytest.raises(ValueError):
            store.add(COMPACT, COMPACT_CARD, "Rack")


def test_settings_default_and_change(store):
    from headhunter.store import Settings

    assert store.settings() == Settings()
    store.set_setting("write_gain", "on")
    store.set_setting("restore_after", "1.5")
    store.set_setting("web_port", "9000")
    settings = store.settings()
    assert (settings.write_gain, settings.restore_after, settings.web_port) == (True, 1.5, 9000)


@pytest.mark.parametrize(
    "key, text",
    [("write_gain", "maybe"), ("restore_after", "0"), ("restore_after", "abc"), ("web_port", "80"), ("colour", "red")],
)
def test_bad_settings_are_refused(store, key, text):
    with pytest.raises(ValueError):
        store.set_setting(key, text)


def test_changes_from_elsewhere_are_noticed(tmp_path):
    path = tmp_path / "headhunter.db"
    with Store(path) as watcher, Store(path) as other:
        before = watcher.data_version()
        other.set_setting("write_names", "on")
        assert watcher.data_version() != before
        assert watcher.settings().write_names


@pytest.mark.parametrize("text, expected", [("headhunter", "headhunter"), ("MASTER-Box", "master-box")])
def test_web_names(store, text, expected):
    store.set_setting("web_name", text)
    assert store.settings().web_name == expected


@pytest.mark.parametrize("text", ["-bad", "bad-", "has space", "dot.ted", ""])
def test_bad_web_names(store, text):
    with pytest.raises(ValueError):
        store.set_setting("web_name", text)



def test_consoles_outside_the_arrangement_are_remembered_but_not_run(store):
    store.add(RACK, RACK_CARD, "RACK", SLAVE)
    store.add(COMPACT, COMPACT_CARD, "COMPACT")  # Not placed in the arrangement
    assert [p.display_name for p in store.pairings()] == ["RACK"]
    assert [(p.display_name, p.role) for p in store.consoles()] == [("COMPACT", None), ("RACK", SLAVE)]


def test_arrangements_keep_a_history(store):
    store.add(RACK, RACK_CARD, "RACK")
    store.add(COMPACT, COMPACT_CARD, "COMPACT")
    assert store.arrange(COMPACT.mac, [RACK.mac])
    assert not store.arrange(COMPACT.mac, [RACK.mac])  # The same again changes nothing
    assert store.arrange(RACK.mac, [COMPACT.mac])  # Swapped
    history = store.history()
    assert [(h["master"], h["slaves"], h["current"]) for h in history] == [
        ("RACK", ["COMPACT"], True), ("COMPACT", ["RACK"], False),
    ]

    assert store.use_arrangement(history[1]["id"])  # Back to the first layout, as a new entry
    assert store.arrangement() == (COMPACT.mac, [RACK.mac])
    assert len(store.history()) == 3


def test_a_console_cannot_be_both(store):
    store.add(RACK, RACK_CARD, "RACK")
    with pytest.raises(ValueError):
        store.arrange(RACK.mac, [RACK.mac])
    with pytest.raises(ValueError):
        store.arrange(None, [RACK.mac, RACK.mac])


def test_moving_a_console_to_the_other_slot_empties_its_old_one(store):
    store.add(RACK, RACK_CARD, "RACK", SLAVE)
    store.add(COMPACT, COMPACT_CARD, "COMPACT", MASTER)
    store.set_role(RACK.mac, MASTER)
    assert store.arrangement() == (RACK.mac, [])


def test_buttons_stay_with_their_console(store):
    store.add(COMPACT, COMPACT_CARD, "COMPACT", MASTER)
    store.set_buttons(COMPACT.mac, 3, 4)
    store.add(RACK, RACK_CARD, "RACK")
    store.arrange(RACK.mac, [])  # The Compact is taken out...
    store.arrange(COMPACT.mac, [RACK.mac])  # ...and put back
    assert store.by_console_mac(COMPACT.mac).gain_gpio == 3


def test_forgetting_a_console_empties_its_slot(store):
    store.add(RACK, RACK_CARD, "RACK", SLAVE)
    store.add(COMPACT, COMPACT_CARD, "COMPACT", MASTER)
    store.remove(RACK.mac)
    assert store.arrangement() == (COMPACT.mac, [])


def test_version_5_databases_are_upgraded(tmp_path):
    path = tmp_path / "v5.db"
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE consoles (console_mac TEXT PRIMARY KEY, console_name TEXT NOT NULL,
            console_model TEXT NOT NULL, console_serial TEXT NOT NULL, dante_mac TEXT NOT NULL UNIQUE,
            dante_name TEXT NOT NULL, display_name TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'STAGE', gain_gpio INTEGER, phantom_gpio INTEGER);
        CREATE UNIQUE INDEX consoles_display_name_nocase ON consoles (display_name COLLATE NOCASE);
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO consoles VALUES ('rack', 'n', 'wing-rack', 's', 'd1', 'WingRack', 'RACK', 't', 't', 'STAGE', NULL, NULL);
        INSERT INTO consoles VALUES ('compact', 'n', 'wing-compact', 's', 'd2', 'WingCompact', 'COMPACT', 't', 't', 'FOH', 3, 4);
        INSERT INTO settings VALUES ('write_gain', 'on');
        PRAGMA user_version = 5;
        """
    )
    db.commit()
    db.close()
    with Store(path) as store:
        assert store.arrangement() == ("compact", ["rack"])
        assert [(p.display_name, p.role, p.gain_gpio) for p in store.pairings()] == [("COMPACT", MASTER, 3), ("RACK", SLAVE, None)]
        assert store.settings().write_gain
        with pytest.raises(ValueError):
            store.add(COMPACT, COMPACT_CARD, "rack")  # Names are still unique, ignoring case


def test_remembering_adds_or_updates_a_console(store):
    store.add(COMPACT, COMPACT_CARD, "COMPACT", MASTER)
    store.set_buttons(COMPACT.mac, 3, 4)
    other_card = DiscoveredDanteDevice("WingCompact-2", "10.0.0.14", "00:1d:c1:00:00:09", "wing64 B")
    updated = store.remember(COMPACT, other_card, "MASTER")
    assert (updated.dante_name, updated.display_name, updated.gain_gpio, updated.role) == ("WingCompact-2", "MASTER", 3, MASTER)
    added = store.remember(RACK, RACK_CARD, "RACK")
    assert added.role is None  # Remembered, but not in the arrangement


@pytest.mark.parametrize("card, name, message", [(RACK_CARD, "OTHER", "already paired with RACK"), (COMPACT_CARD, "rack", "already called RACK")])
def test_remembering_refuses_what_another_console_has(store, card, name, message):
    store.add(RACK, RACK_CARD, "RACK")
    with pytest.raises(ValueError, match=message):
        store.remember(COMPACT, card, name)



DRUMS = DiscoveredConsole("10.0.0.4", "Drum-Rack", "wing-rack", "S3", "3.1.2", "00:00:00:00:00:03")
DRUMS_CARD = DiscoveredDanteDevice("WingDrums", "10.0.0.14", "00:1d:c1:00:00:03", "wing64 B")


def test_any_number_of_slave_consoles(store):
    store.add(COMPACT, COMPACT_CARD, "COMPACT", MASTER)
    store.add(RACK, RACK_CARD, "RACK", SLAVE)
    store.add(DRUMS, DRUMS_CARD, "DRUMS", SLAVE)
    assert store.arrangement() == (COMPACT.mac, [RACK.mac, DRUMS.mac])
    assert {p.display_name: p.role for p in store.pairings()} == {"COMPACT": MASTER, "RACK": SLAVE, "DRUMS": SLAVE}
    assert store.history()[0]["slaves"] == ["RACK", "DRUMS"]

    store.set_role(RACK.mac, None)  # Taken out, and still remembered
    assert store.arrangement() == (COMPACT.mac, [DRUMS.mac])
    assert store.by_display_name("RACK").role is None


def test_forgetting_a_slave_console_takes_it_out_of_every_arrangement(store):
    store.add(COMPACT, COMPACT_CARD, "COMPACT", MASTER)
    store.add(RACK, RACK_CARD, "RACK", SLAVE)
    store.add(DRUMS, DRUMS_CARD, "DRUMS", SLAVE)
    store.remove(RACK.mac)
    assert store.arrangement() == (COMPACT.mac, [DRUMS.mac])
    assert all("RACK" not in h["slaves"] for h in store.history())


def test_version_6_databases_are_upgraded(tmp_path):
    path = tmp_path / "v6.db"
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE consoles (console_mac TEXT PRIMARY KEY, console_name TEXT NOT NULL,
            console_model TEXT NOT NULL, console_serial TEXT NOT NULL, dante_mac TEXT NOT NULL UNIQUE,
            dante_name TEXT NOT NULL, display_name TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL, gain_gpio INTEGER, phantom_gpio INTEGER);
        CREATE UNIQUE INDEX consoles_display_name_nocase ON consoles (display_name COLLATE NOCASE);
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE arrangements (id INTEGER PRIMARY KEY AUTOINCREMENT,
            foh_mac TEXT REFERENCES consoles (console_mac) ON DELETE SET NULL,
            stage_mac TEXT REFERENCES consoles (console_mac) ON DELETE SET NULL,
            created_at TEXT NOT NULL);
        INSERT INTO consoles VALUES ('rack', 'n', 'wing-rack', 's', 'd1', 'WingRack', 'RACK', 't', 't', NULL, NULL);
        INSERT INTO consoles VALUES ('compact', 'n', 'wing-compact', 's', 'd2', 'WingCompact', 'COMPACT', 't', 't', 3, 4);
        INSERT INTO arrangements (foh_mac, stage_mac, created_at) VALUES ('rack', 'compact', '2026-12-01T00:00:00+00:00');
        INSERT INTO arrangements (foh_mac, stage_mac, created_at) VALUES ('compact', 'rack', '2026-12-02T00:00:00+00:00');
        INSERT INTO arrangements (foh_mac, stage_mac, created_at) VALUES ('compact', NULL, '2026-12-03T00:00:00+00:00');
        PRAGMA user_version = 6;
        """
    )
    db.commit()
    db.close()
    with Store(path) as store:
        assert store.arrangement() == ("compact", [])
        assert [(h["master"], h["slaves"]) for h in store.history()] == [
            ("COMPACT", []), ("COMPACT", ["RACK"]), ("RACK", ["COMPACT"]),
        ]
        store.add(DRUMS, DRUMS_CARD, "DRUMS")
        assert store.arrange("compact", ["rack", DRUMS.mac])

def test_version_7_databases_are_upgraded(tmp_path):
    path = tmp_path / "v7.db"
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE consoles (console_mac TEXT PRIMARY KEY, console_name TEXT NOT NULL,
            console_model TEXT NOT NULL, console_serial TEXT NOT NULL, dante_mac TEXT NOT NULL UNIQUE,
            dante_name TEXT NOT NULL, display_name TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL, gain_gpio INTEGER, phantom_gpio INTEGER);
        CREATE UNIQUE INDEX consoles_display_name_nocase ON consoles (display_name COLLATE NOCASE);
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE arrangements (id INTEGER PRIMARY KEY AUTOINCREMENT,
            foh_mac TEXT REFERENCES consoles (console_mac) ON DELETE SET NULL, created_at TEXT NOT NULL);
        CREATE TABLE arrangement_stages (
            arrangement_id INTEGER NOT NULL REFERENCES arrangements (id) ON DELETE CASCADE,
            console_mac TEXT NOT NULL REFERENCES consoles (console_mac) ON DELETE CASCADE,
            position INTEGER NOT NULL, PRIMARY KEY (arrangement_id, console_mac));
        INSERT INTO consoles VALUES ('rack', 'n', 'wing-rack', 's', 'd1', 'WingRack', 'RACK', 't', 't', NULL, NULL);
        INSERT INTO consoles VALUES ('compact', 'n', 'wing-compact', 's', 'd2', 'WingCompact', 'COMPACT', 't', 't', 3, 4);
        INSERT INTO arrangements (foh_mac, created_at) VALUES ('compact', '2026-12-04T00:00:00+00:00');
        INSERT INTO arrangement_stages VALUES (1, 'rack', 0);
        PRAGMA user_version = 7;
        """
    )
    db.commit()
    db.close()
    with Store(path) as store:
        assert store.arrangement() == ("compact", ["rack"])
        assert [(p.display_name, p.role) for p in store.pairings()] == [("COMPACT", MASTER), ("RACK", SLAVE)]
        store.remove("rack")
        assert store.arrangement() == ("compact", [])  # Forgetting a console still takes it out of the arrangement



def test_a_console_can_have_no_dante_card(tmp_path):
    with Store(tmp_path / "h.db") as store:
        store.add(RACK, RACK_CARD, "RACK", SLAVE)
        store.add(DRUMS, None, "DRUMS", SLAVE)
        store.remember(COMPACT, None, "COMPACT")  # Two consoles without a card is fine
        drums = store.by_display_name("DRUMS")
        assert (drums.dante_mac, drums.dante_name) == (None, None)
        store.remember(DRUMS, DRUMS_CARD, "DRUMS")  # A card can be added later
        assert store.by_display_name("DRUMS").dante_name == "WingDrums"
        with pytest.raises(ValueError, match="already paired with RACK"):
            store.remember(COMPACT, RACK_CARD, "COMPACT")


def test_version_8_databases_are_upgraded(tmp_path):
    path = tmp_path / "v8.db"
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE consoles (console_mac TEXT PRIMARY KEY, console_name TEXT NOT NULL,
            console_model TEXT NOT NULL, console_serial TEXT NOT NULL, dante_mac TEXT NOT NULL UNIQUE,
            dante_name TEXT NOT NULL, display_name TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL, gain_gpio INTEGER, phantom_gpio INTEGER);
        CREATE UNIQUE INDEX consoles_display_name_nocase ON consoles (display_name COLLATE NOCASE);
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE arrangements (id INTEGER PRIMARY KEY AUTOINCREMENT,
            master_mac TEXT REFERENCES consoles (console_mac) ON DELETE SET NULL, created_at TEXT NOT NULL);
        CREATE TABLE arrangement_slaves (
            arrangement_id INTEGER NOT NULL REFERENCES arrangements (id) ON DELETE CASCADE,
            console_mac TEXT NOT NULL REFERENCES consoles (console_mac) ON DELETE CASCADE,
            position INTEGER NOT NULL, PRIMARY KEY (arrangement_id, console_mac));
        INSERT INTO consoles VALUES ('rack', 'n', 'wing-rack', 's', 'd1', 'WingRack', 'RACK', 't', 't', NULL, NULL);
        INSERT INTO consoles VALUES ('compact', 'n', 'wing-compact', 's', 'd2', 'WingCompact', 'COMPACT', 't', 't', 3, 4);
        INSERT INTO arrangements (master_mac, created_at) VALUES ('compact', '2026-12-05T00:00:00+00:00');
        INSERT INTO arrangement_slaves VALUES (1, 'rack', 0);
        PRAGMA user_version = 8;
        """
    )
    db.commit()
    db.close()
    with Store(path) as store:
        assert store.arrangement() == ("compact", ["rack"])
        assert [(p.display_name, p.dante_name, p.gain_gpio) for p in store.pairings()] == [
            ("COMPACT", "WingCompact", 3), ("RACK", "WingRack", None),
        ]
        store.add(DRUMS, None, "DRUMS")
        with pytest.raises(ValueError):
            store.add(DRUMS, None, "rack")  # Names are still unique, ignoring case
