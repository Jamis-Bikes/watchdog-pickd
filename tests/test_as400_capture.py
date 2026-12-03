"""
Tests for the AS400 capture LOOP logic (pure, no GUI / no macOS).

A FakeDriver feeds canned screens so we can assert the F5/ENTER/END OF ORDER
flow and the multi-page accumulation without driving Mocha.
"""

import shutil
import subprocess

import pytest

from as400_capture import (
    KEY_CODES,
    OSASCRIPT_TIMEOUT_DEFAULT,
    PAGE_WAIT_DEFAULT,
    STATE_CUSTOMER_DISPLAY,
    STATE_DISCONNECTED,
    STATE_LOGIN,
    STATE_MENU,
    STATE_MESSAGE,
    STATE_ORDER_INQUIRY,
    STATE_ORDER_SEARCH,
    STATE_STOCK_INQUIRY,
    STATE_UNKNOWN,
    AS400Disconnected,
    AS400ManualLoginRequired,
    AS400SessionClosed,
    CaptureError,
    MochaDriver,
    OrderNotFound,
    OrderVoidSkip,
    _env_float,
    _has_end_marker,
    _is_invalid_order,
    _is_message_info_screen,
    _is_order_header_screen,
    _is_void_order,
    bootstrap_session,
    build_copy_screen_script,
    build_focus_script,
    build_read_screen_script,
    capture_order,
    classify_screen,
    restart_as400_session,
    run_login,
)

# A VOID order's header (operator report 2026-06-11). Pressing F5 on it is what
# routes to the dead-end message screen — so we must skip on the HEADER, pre-F5.
VOID_HEADER = """                            O R D E R   I N Q U I R Y
 Order Number: 880138                       Account Number: VOID
 Bill VOID VOID VOID VOID
                                   Cmd5            Cmd6
                                    DETAILS         RETURN TO SELECT"""

# The 'ADDITIONAL MESSAGE INFORMATION' dead-end a VOID order can route to (operator
# report 2026-06-11): a BAS-#### error + 'No matching key' + an 'Option:' prompt.
ADDL_MSG_SCREEN = """                                                              XP
                         ADDITIONAL MESSAGE INFORMATION
    BAS-5065  Options (  23 )
    Line 1800: No matching key
    There is no additional information for this message.
    Option:"""

# A logged-in "order search" screen, used as the pre-capture check screen.
READY = "O R D E R   N U M B E R: ______"

# Real captures from the login flow (see docs §3.1), used to lock classify_screen.
SIGN_ON_SCREEN = """                                   Sign On
                                               System  . . . . . :   S104DPPM
                User  . . . . . . . . . . . . . .
                Password  . . . . . . . . . . . .
                Program/procedure . . . . . . . .
                                        (C) COPYRIGHT IBM CORP. 1980, 1999."""

MESSAGE_SCREEN = """                               Message Display                                XP
 SYS-7300     also routed to W1 from jobname - XP150044       Time- 20:02:55
  The 3 option was taken to this message
                          Press Enter to continue"""

MENU_SCREEN = """ COMMAND                      SALESN Options                                 XP
  01. Customer Inquiry
  02. Stock File Inquiry
  03. Order Inquiry
  04. Accounts Receivable Inquiry
 Ready for option number or command"""

# Empty order-search screen (after picking 3 from the menu).
ORDER_SEARCH_SCREEN = """                            O R D E R   I N Q U I R Y
 Order Number:                              Account Number:
 Alpha Search:                                     Invoice:"""

# Header page after typing an order number.
ORDER_HEADER_SCREEN = """                            O R D E R   I N Q U I R Y
 Order Number: 880009                       Account Number: 0003574 00
 Bill BIKES AND MORE                   Ship BIKES AND MORE
      2133 NW 6TH STREET                    2133 NW 6TH STREET
 Order Total          453.95
                                   Cmd5            Cmd6                 Cmd7
                                    DETAILS         RETURN TO SELECT     EXIT"""

# Items page after F5, with the END OF ORDER marker.
ORDER_ITEMS_END_SCREEN = """                            O R D E R   I N Q U I R Y
 Order Number: 880009                       Account Number: 0003574 00
 Quant  Quant  Stock #   W/H   Description                       Unit    Extend
     1      1  03 4068 BK  F   EXPLORER A2 17 2025 GLOSS BLAC  388.95    388.95
                                END OF ORDER                             388.95"""


# The FULL SALESN menu (Rafael, 2026-09-01). The old fixture only listed the first
# four options; six more exist, including Order Entry and Sign Off.
FULL_MENU_SCREEN = """ COMMAND                      SALESN Options                                 XT


  01. Customer Inquiry
  02. Stock File Inquiry
  03. Order Inquiry
  04. Accounts Receivable Inquiry

  06. Display Print Status
  07. Set Terminal Functions


  09. Order Entry
  10. Order Turn - California



      24. Sign Off


 Ready for option number or command"""

# CUSTOMER DISPLAY — menu option 01 (Rafael, 2026-09-01). This is where the dealer's
# phone and e-mail live; the order screens carry neither. Reached with 1 → ENTER →
# customer number → TAB → 00 → ENTER. Its own legend gives Cmd7 EXIT as the way out.
CUSTOMER_DISPLAY_SCREEN = """                       C U S T O M E R    D I S P L A Y
   cfvdet01
  Account Number: 0009981 00

  Name           SHREWSBURY BICYCLES INC.
  Address        765 BROAD STREET

  City           SHREWSBURY       NJ  07702
  Phone No       732 7412799
  Fax No                       Salesman ID   179 LAMBERT/PARSONS
  EMAIL Address  INFO@SHREWSBURYBICYCLES.COM
  Cr Limit - Bikes     10000.00
  Cr Limit - Parts          .00
  Terms Code         28 NET 30 DAYS

    Size of Store:
    # of Locations:
    Bike Buyer:      ACT# 2385  ROUT# 0353
    Parts Buyer:
    Other Buyer:

 ---- Lines ---
 Cmd1    Cmd2  Cmd3        Cmd4     Cmd5     Cmd10  Cmd11  Cmd12    Cmd6   Cmd7
  Product Comp  Closest Dlr POP Info CallBack Top10  Commit PreSeas  Prior  EXIT"""

# STOCK INQUIRY — menu option 02 (Rafael, 2026-09-02), the option that carried
# "❓ sin explorar" since the screen map was written. Reached with 2 → ENTER →
# the SKU's digits WITHOUT the dash → TAB → the 2- (or 3-) character colour code
# → TAB → X. '03-3933BK' is typed '033933' · 'BK' · 'X'. Out with F6·F6·F7.
#
# Three things this screen settles, and they are why the fixture exists:
#   - `Description` is the catalogue name we are missing (docs/sku-catalog-enrichment.md).
#   - `Weight: 36` is NOT a scale reading: PickD has 33.6 lb weight_verified for
#     this same bike. Whatever AS400 stores there, it is not the shipping weight.
#   - There are NO carton dimensions anywhere on it, so the measuring queue is
#     not something AS400 can answer.
STOCK_INQUIRY_SCREEN = """                            S T O C K   I N Q U I R Y

  Stock Number: 03 3933 BK      B-Bike/P-Part: B    Model Year: 2025
  Description:  CODA S2 L16 2026 GLOSS BLACK

     Inventory  NJ       FL       CA                 Price  Quantity
  On Hand       56        0        0       Each    380.95         49
  On Order       0        0        0    Level 1    358.95         99
  Available     56        0        0          2    347.95        199
  Open PO        0        0        0          3       .00          0
                                              4       .00          0
  Next Purchase Order
  Est Del     Quantity     Vendor No:      0136
                           Alternate Ven:  03393

  Unit Meas:   EA
  First Cost                Bin Location:  1        Status Code:
  Freight                 Stock Location:
  Duty %                          Weight:    36
  Broker                  Commission Pct:  3
  Harbor Fee%                  Cost Code:  1
  Landed Cost
                     Cmd10                                          Cmd7
                      NOTES                                          EXIT"""

# Cmd10 NOTES, reached from the screen above (Rafael, 2026-09-02). PARTIAL paste:
# the header only, because the notes body came back empty. Kept anyway, because
# the header is the whole problem — see the test below.
STOCK_NOTES_SCREEN = """                            S T O C K   I N Q U I R Y
                                                                   (Cmd7-Exit)
  Stock Number: 03 3933 BK      CODA S2 L16 2026 GLOSS BLACK"""


class FakeDriver:
    """Replays a list of screens and records the keys pressed."""

    def __init__(self, screens=None):
        self._screens = list(screens or [])
        self._idx = -1  # first copy_screen returns screens[0]
        self.keys = []
        self.typed = None
        self.focused = False
        self.launched = False
        self.actions = []  # ordered ("text"|"key", value) for login assertions

    def launch(self):
        self.launched = True

    def focus(self):
        self.focused = True

    def type_text(self, text):
        self.typed = text
        self.actions.append(("text", text))

    def key(self, name):
        # The fake used to accept ANY key name, so code could press something the
        # real driver has no key code for and every test still passed. That is
        # exactly how the F6·F6·F7 recovery shipped broken: MochaDriver knew only
        # F5 and F6, and it died on "Unknown key: f7" in front of the operator.
        assert name.lower() in KEY_CODES, f"MochaDriver cannot press {name!r} — see KEY_CODES"
        self.keys.append(name.lower())
        self.actions.append(("key", name.lower()))

    def copy_screen(self):
        self._idx += 1
        return self._screens[self._idx]


def test_single_item_page_stops_immediately():
    # pre-check ready screen, header, then one items page with END OF ORDER
    driver = FakeDriver(
        [READY, "O R D E R  I N Q U I R Y\nCUSTOMER HEADER", "ITEM 1\nITEM 2\nEND OF ORDER"]
    )
    text = capture_order("880005", driver, page_wait=0)

    # No explicit focus() any more: the screen read brings the emulator up itself,
    # in the same script, so calling both was two Apple events asking one question.
    assert not driver.focused
    assert driver.typed == "880005"
    # F6 (new search), F5 once to enter items, no ENTER (marker on first items page)
    assert driver.keys == ["f6", "f5"]
    assert "O R D E R  I N Q U I R Y\nCUSTOMER HEADER" in text
    assert "END OF ORDER" in text


def test_multi_page_pages_with_enter_until_marker():
    driver = FakeDriver(
        [
            READY,  # pre-capture check
            "O R D E R  I N Q U I R Y\nCUSTOMER HEADER",  # page 1 (header)
            "ITEM 1\nITEM 2",  # items page 1 (no marker)
            "ITEM 3\nITEM 4",  # items page 2 (no marker)
            "ITEM 5\nEND OF ORDER",  # items page 3 (marker)
        ]
    )
    text = capture_order("880006", driver, page_wait=0)

    # F6 (new search), F5 once, then ENTER between item pages (2 ENTERs for 3 pages)
    assert driver.keys == ["f6", "f5", "enter", "enter"]
    for chunk in [
        "O R D E R  I N Q U I R Y\nCUSTOMER HEADER",
        "ITEM 1",
        "ITEM 3",
        "ITEM 5",
        "END OF ORDER",
    ]:
        assert chunk in text


def test_marker_is_case_insensitive():
    driver = FakeDriver([READY, "ORDER INQUIRY", "item\nend of order"])
    text = capture_order("1", driver, page_wait=0)
    assert "end of order" in text
    assert driver.keys == ["f6", "f5"]


def test_marker_ignores_extra_whitespace():
    # 5250 captures may space out letters/words
    assert _has_end_marker("... E N D  O F  O R D E R")
    assert _has_end_marker("items\nEND   OF\nORDER")
    assert not _has_end_marker("END OF LINE")


def test_stops_with_spaced_out_marker():
    driver = FakeDriver([READY, "ORDER INQUIRY", "ITEM 1", "E N D   O F   O R D E R"])
    capture_order("7", driver, page_wait=0)
    assert driver.keys == ["f6", "f5", "enter"]  # F6 search, F5 items, one ENTER, then stop


def test_raises_when_marker_never_appears():
    # Distinct pages so the loop keeps advancing until it hits the max_pages cap.
    driver = FakeDriver([READY, "ORDER INQUIRY"] + [f"ITEMS PAGE {n}" for n in range(50)])
    with pytest.raises(CaptureError):
        capture_order("999", driver, page_wait=0, max_pages=5)


# ── Continuing from an order already on screen (operator report 2026-09-01) ──
# "Cuando busco una orden, aunque ya esté en AS400 y el watcher la vea, la vuelve a
# buscar, retrocediendo un paso en el proceso." The pre-check read IS the header;
# F6 + re-typing walks back to the search screen to reach the page already shown.


def test_is_order_header_screen_detector():
    assert _is_order_header_screen(ORDER_HEADER_SCREEN, "880009")
    # A different order on screen is not ours.
    assert not _is_order_header_screen(ORDER_HEADER_SCREEN, "880010")
    # Same order, but the ITEMS view — continuing from it would capture an order
    # that starts in the middle.
    assert not _is_order_header_screen(ORDER_ITEMS_END_SCREEN, "880009")
    # Screens with no order on them.
    assert not _is_order_header_screen(ORDER_SEARCH_SCREEN, "880009")
    assert not _is_order_header_screen(INVALID_ORDER_SCREEN, "999999")
    assert not _is_order_header_screen(READY, "880009")
    assert not _is_order_header_screen(ORDER_HEADER_SCREEN, None)
    # 5250 letter-spacing must not break the match.
    assert _is_order_header_screen("O r d e r  N u m b e r :  8 8 0 0 0 9\n Bill ACME", "880009")


def test_continues_from_the_order_already_on_screen():
    driver = FakeDriver([ORDER_HEADER_SCREEN, "ITEM 1\nEND OF ORDER"])
    text = capture_order("880009", driver, page_wait=0)

    assert driver.keys == ["f5"]  # straight to the items view — no F6
    assert driver.typed is None  # nothing re-typed
    assert "Order Number: 880009" in text
    assert "END OF ORDER" in text


def test_does_not_continue_from_a_different_order():
    driver = FakeDriver(
        [ORDER_HEADER_SCREEN, "O R D E R  I N Q U I R Y\nCUSTOMER HEADER", "ITEM\nEND OF ORDER"]
    )
    capture_order("880010", driver, page_wait=0)

    assert driver.keys == ["f6", "f5"]
    assert driver.typed == "880010"


def test_does_not_continue_from_an_items_page_of_the_same_order():
    # The screen shows order 880009 but we are mid-order: reusing it would drop
    # every line above the current page.
    driver = FakeDriver([ORDER_ITEMS_END_SCREEN, ORDER_HEADER_SCREEN, "ITEM\nEND OF ORDER"])
    capture_order("880009", driver, page_wait=0)

    assert driver.keys == ["f6", "f5"]
    assert driver.typed == "880009"


def test_continuing_can_be_turned_off():
    # AS400_REUSE_HEADER=0 on Bay 2 restores the old path without a deploy.
    driver = FakeDriver([ORDER_HEADER_SCREEN, ORDER_HEADER_SCREEN, "ITEM\nEND OF ORDER"])
    capture_order("880009", driver, page_wait=0, reuse_header=False)

    assert driver.keys == ["f6", "f5"]
    assert driver.typed == "880009"


def test_void_order_already_on_screen_still_skips_before_f5():
    # The guards run on the reused screen exactly as on a freshly typed one.
    driver = FakeDriver([VOID_HEADER])
    with pytest.raises(OrderVoidSkip):
        capture_order("880138", driver, page_wait=0, reuse_header=True)
    assert "f5" not in driver.keys


# ── Tunability and guards (plan F1) ─────────────────────────────────────────


def test_env_float_reads_a_value_and_falls_back_on_garbage(monkeypatch):
    monkeypatch.setenv("AS400_TEST_KNOB", "1.25")
    assert _env_float("AS400_TEST_KNOB", 9.0) == 1.25
    monkeypatch.setenv("AS400_TEST_KNOB", "  ")
    assert _env_float("AS400_TEST_KNOB", 9.0) == 9.0
    # Garbage must not take the capture down — it warns and uses the default.
    monkeypatch.setenv("AS400_TEST_KNOB", "muy rapido")
    assert _env_float("AS400_TEST_KNOB", 9.0) == 9.0
    monkeypatch.delenv("AS400_TEST_KNOB")
    assert _env_float("AS400_TEST_KNOB", 9.0) == 9.0


def test_the_defaults_are_the_values_that_were_hardcoded():
    # Turning the waits into knobs must not change behaviour by itself.
    assert PAGE_WAIT_DEFAULT == 0.8
    assert OSASCRIPT_TIMEOUT_DEFAULT == 10.0


def test_page_wait_comes_from_the_environment_when_not_passed(monkeypatch):
    monkeypatch.setenv("AS400_PAGE_WAIT", "0")
    slept = []
    monkeypatch.setattr("as400_capture.time.sleep", lambda s: slept.append(s))
    driver = FakeDriver([READY, "ORDER INQUIRY", "item\nEND OF ORDER"])
    capture_order("880005", driver)  # no page_wait argument
    assert slept and all(s == 0 for s in slept)


def test_a_non_numeric_order_number_never_reaches_the_terminal():
    driver = FakeDriver([READY])
    with pytest.raises(OrderNotFound):
        capture_order('88" or so', driver, page_wait=0)
    assert driver.keys == []
    assert driver.typed is None


def test_type_text_escapes_a_quote_instead_of_breaking_the_script():
    driver = MochaDriver()
    sent = []
    driver._osascript = lambda script: sent.append(script)
    driver.type_text('88"13')
    assert sent == ['tell application "System Events" to keystroke "88\\"13"']


# ── One osascript per screen read (plan F2/F3) ──────────────────────────────

_SCRIPTS = {
    "copy by name": build_copy_screen_script("Mocha TN5250", None, 0.4, 0.15, 0.2),
    "copy by bundle id": build_copy_screen_script("x", "com.mochasoft.tn5250", 0.4, 0.15, 0.2),
    "focus by name": build_focus_script("Mocha TN5250", None, 0.4),
    "focus by bundle id": build_focus_script("x", "com.mochasoft.tn5250", 0.4),
    "delays at zero": build_copy_screen_script("Mocha TN5250", None, 0, 0, 0),
    "whole read by name": build_read_screen_script("Mocha TN5250", None, 0.4, 0.15, "__S__1", 1.0),
    "whole read by bundle id": build_read_screen_script(
        "x", "dk.mochasoft.tn5250", 0.4, 0.15, "__S__1", 1.0
    ),
}


@pytest.mark.skipif(shutil.which("osacompile") is None, reason="macOS only")
@pytest.mark.parametrize("name", sorted(_SCRIPTS))
def test_the_generated_applescript_compiles(name, tmp_path):
    """Compiles it — never runs it (running would grab the keyboard of whatever
    machine the suite is on). A syntax error here would only ever show up as a
    dead capture on the Bay 2 Mac."""
    result = subprocess.run(
        ["osacompile", "-o", str(tmp_path / "check.scpt"), "-e", _SCRIPTS[name]],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_a_bundle_id_is_resolved_at_run_time_not_compile_time():
    # 'tell application id "..."' resolves when the script COMPILES, so on a
    # machine without that bundle installed the whole read would fail — and this
    # script is the read now, not just the focus.
    script = _SCRIPTS["copy by bundle id"]
    assert "tell application id" not in script
    assert "every application process whose bundle identifier is" in script
    assert "isn't running" in script


def test_the_read_only_activates_when_the_emulator_is_not_in_front():
    script = _SCRIPTS["copy by name"]
    assert (
        'if (name of first application process whose frontmost is true) is not "Mocha TN5250"'
        in script
    )
    assert 'set frontmost of process "Mocha TN5250" to true' in script
    assert "delay 0.4" in script  # the settle pause only runs inside the if


def test_an_app_name_with_a_quote_is_refused_instead_of_building_a_broken_script():
    with pytest.raises(CaptureError):
        build_focus_script('Mocha "TN5250"', None, 0.4)


class _FakeRun:
    def __init__(self, stdout=""):
        self.stdout = stdout


def test_a_screen_read_is_one_osascript_call(monkeypatch):
    # Three processes used to do this: ~140 ms each just to start, and ~140 ms of
    # daylight between the select-all and the copy for another app to steal focus.
    driver = MochaDriver(app_name="Mocha TN5250")
    scripts = []
    driver._osascript = scripts.append
    monkeypatch.setattr("as400_capture.subprocess.run", lambda *a, **k: _FakeRun("SCREEN TEXT"))

    assert driver.copy_screen() == "SCREEN TEXT"
    assert len(scripts) == 1
    assert 'keystroke "a" using command down' in scripts[0]
    assert 'keystroke "c" using command down' in scripts[0]
    assert "frontmost" in scripts[0]


def test_the_old_three_call_shape_is_one_env_var_away(monkeypatch):
    # AS400_SINGLE_SCRIPT=0 is both the revert lever and how the BEFORE gets
    # measured on Bay 2: everything ships on main, so update.sh brings every phase
    # at once and only a switch keeps the baseline honest.
    monkeypatch.setenv("AS400_SINGLE_SCRIPT", "0")
    monkeypatch.setattr("as400_capture.time.sleep", lambda s: None)
    driver = MochaDriver(app_name="Mocha TN5250")
    scripts = []
    driver._osascript = scripts.append
    monkeypatch.setattr("as400_capture.subprocess.run", lambda *a, **k: _FakeRun("SCREEN TEXT"))

    assert driver.copy_screen() == "SCREEN TEXT"
    assert len(scripts) == 3  # activate, Cmd+A, Cmd+C
    assert "frontmost" not in scripts[0] or "is not" not in scripts[0]  # unconditional activate


def test_the_clipboard_is_polled_not_slept_on(monkeypatch):
    # As soon as the copy lands the read returns; it does not sit out a fixed
    # 0.2s. Two pbpaste calls here: the sentinel, then the screen.
    monkeypatch.setenv("AS400_CLIP_POLL", "0")
    driver = MochaDriver(app_name="Mocha TN5250")
    driver._osascript = lambda script: None
    reads = {"n": 0}
    written = {}

    def fake_run(cmd, **kwargs):
        if cmd == ["pbcopy"]:
            written["sentinel"] = kwargs["input"]
            return _FakeRun()
        reads["n"] += 1
        return _FakeRun(written["sentinel"] if reads["n"] == 1 else "SCREEN TEXT")

    monkeypatch.setattr("as400_capture.subprocess.run", fake_run)
    assert driver.copy_screen() == "SCREEN TEXT"
    assert reads["n"] == 2


def test_the_copy_script_no_longer_sleeps_after_the_copy():
    # The trailing delay is what the clipboard poll replaces.
    script = build_copy_screen_script("Mocha TN5250", None, 0.4, 0.15, 0.0)
    assert script.rstrip().endswith('keystroke "c" using command down\n  delay 0.0\nend tell')


def test_the_whole_read_can_be_one_process(monkeypatch):
    # On Bay 2 a process costs ~0.52s, so spawning pbcopy and pbpaste around the
    # script cost more than the copy itself. This path does the lot in one.
    monkeypatch.setenv("AS400_READ_IN_SCRIPT", "1")
    driver = MochaDriver(app_name="Mocha TN5250")
    scripts = []

    def fake_osascript(script, capture=False):
        scripts.append(script)
        return "SCREEN TEXT\n"  # osascript adds the newline

    driver._osascript = fake_osascript
    monkeypatch.setattr(
        "as400_capture.subprocess.run", lambda *a, **k: pytest.fail("no process should be spawned")
    )

    assert driver.copy_screen() == "SCREEN TEXT"
    assert len(scripts) == 1
    assert "set the clipboard to" in scripts[0]
    assert "the clipboard as text" in scripts[0]


def test_the_one_process_read_still_fails_loudly_when_nothing_was_copied(monkeypatch):
    monkeypatch.setenv("AS400_READ_IN_SCRIPT", "1")
    driver = MochaDriver(app_name="Mocha TN5250")
    # The script hands back the sentinel it stamped: nothing replaced it.
    driver._osascript = lambda script, capture=False: script.split('"')[1] + "\n"
    with pytest.raises(CaptureError):
        driver.copy_screen()


class MergingDriver(FakeDriver):
    """A driver that can take the keystrokes inside the read, like MochaDriver."""

    supports_steps = True

    def __init__(self, screens):
        super().__init__(screens)
        self.calls = []  # the steps of each read, in order

    def copy_screen(self, steps=()):
        self.calls.append(list(steps))
        for kind, value in steps:  # keep the key log comparable with the old path
            if kind == "key":
                self.key(value)
            elif kind == "text":
                self.type_text(str(value))
        return super().copy_screen()


def test_the_keys_travel_in_the_same_script_as_the_read(monkeypatch):
    monkeypatch.setenv("AS400_READ_IN_SCRIPT", "1")
    driver = MergingDriver(
        [READY, "O R D E R  I N Q U I R Y\nCUSTOMER HEADER", "ITEM\nEND OF ORDER"]
    )
    capture_order("880005", driver, page_wait=0)

    # Three reads for a one-page order, and only three Apple Events with them:
    # the pre-check, F6+number+read, F5+read. It used to be six.
    assert len(driver.calls) == 3
    assert driver.calls[0] == []
    assert driver.calls[1] == [
        ("key", "f6"),
        ("wait", 0),
        ("text", "880005"),
        ("wait", 0),
    ]
    assert driver.calls[2] == [("key", "f5"), ("wait", 0)]


def test_merged_and_unmerged_press_exactly_the_same_keys(monkeypatch):
    screens = [READY, "O R D E R  I N Q U I R Y\nHEADER", "ITEM 1", "ITEM 2\nEND OF ORDER"]

    monkeypatch.delenv("AS400_READ_IN_SCRIPT", raising=False)
    plain = FakeDriver(list(screens))
    capture_order("880005", plain, page_wait=0)

    monkeypatch.setenv("AS400_READ_IN_SCRIPT", "1")
    merged = MergingDriver(list(screens))
    capture_order("880005", merged, page_wait=0)

    assert merged.keys == plain.keys == ["f6", "f5", "enter"]
    assert merged.typed == plain.typed == "880005"


def test_a_read_that_did_not_copy_still_raises(monkeypatch):
    monkeypatch.setenv("AS400_CLIP_TIMEOUT", "0")
    # The sentinel is what makes skipping the activation safe: if Cmd+A/Cmd+C went
    # anywhere else, the clipboard still holds it and we fail loudly instead of
    # parsing whatever another app had.
    driver = MochaDriver(app_name="Mocha TN5250")
    driver._osascript = lambda script: None
    written = {}

    def fake_run(cmd, **kwargs):
        if cmd == ["pbcopy"]:
            written["sentinel"] = kwargs["input"]
            return _FakeRun()
        return _FakeRun(written["sentinel"])  # clipboard never changed

    monkeypatch.setattr("as400_capture.subprocess.run", fake_run)
    with pytest.raises(CaptureError):
        driver.copy_screen()


# ── Waiting for the screen instead of for the clock (plan F4) ───────────────


class PaintingTerminalDriver:
    """A 5250 that draws a page in stages.

    After each transition the FIRST read sees a half-drawn page and every read
    after that sees the finished one — the failure a fixed sleep cannot rule out,
    because 800 ms is a guess about the host, not an answer from it.
    """

    def __init__(self, header, item_pages, partials, precheck=READY):
        self.header = header
        self.item_pages = list(item_pages)
        self.partials = dict(partials)
        self.keys = []
        self.typed = None
        self.idx = -1
        self.pending = []
        self.current = precheck
        self.reads = 0

    def focus(self):
        pass

    def launch(self):
        pass

    def type_text(self, text):
        self.typed = text
        self._goto(self.header)

    def key(self, name):
        name = name.lower()
        assert name in KEY_CODES, f"MochaDriver cannot press {name!r} — see KEY_CODES"
        self.keys.append(name)
        if name == "f5":
            self.idx = 0
            self._goto(self.item_pages[0], self.partials.get(0))
        elif name == "enter":
            # The host advances whether or not we managed to read the whole page.
            # Whatever had not been drawn yet is gone.
            self.idx += 1
            if self.idx < len(self.item_pages):
                self._goto(self.item_pages[self.idx], self.partials.get(self.idx))

    def _goto(self, text, partial=None):
        self.pending = [partial] if partial else []
        self.current = text

    def copy_screen(self):
        self.reads += 1
        return self.pending.pop(0) if self.pending else self.current


# Page 1 arrives in two draws; page 2 completes the order. Reading page 1 while it
# is still being drawn and pressing ENTER anyway loses ITEM 3 for good — the host
# advances whether or not we saw the whole page.
PAGE_1 = "ITEM 1\nITEM 2\nITEM 3"
PAGE_1_HALF_DRAWN = "ITEM 1\nITEM 2"
PAGE_2 = "ITEM 4\nEND OF ORDER"
HEADER_SCREEN = "O R D E R  I N Q U I R Y\nCUSTOMER HEADER"


def test_a_half_painted_page_is_not_accepted(monkeypatch):
    monkeypatch.setenv("AS400_WAIT_FOR_SETTLED", "1")
    driver = PaintingTerminalDriver(HEADER_SCREEN, [PAGE_1, PAGE_2], {0: PAGE_1_HALF_DRAWN})
    text = capture_order("880005", driver, page_wait=0)

    for chunk in ("ITEM 1", "ITEM 2", "ITEM 3", "ITEM 4", "END OF ORDER"):
        assert chunk in text, f"{chunk} missing"


def test_one_read_loses_the_line_that_had_not_been_drawn_yet(monkeypatch):
    # Pins the trade-off instead of leaving it to be found on the floor:
    # AS400_SETTLED_READS=1 is a whole read faster per page AND it can take a page
    # mid-draw, exactly like the fixed sleep did on 2026-06-05. Nothing errors —
    # the order simply arrives short, which is why the Sub-Total guard is the net.
    monkeypatch.setenv("AS400_WAIT_FOR_SETTLED", "1")
    monkeypatch.setenv("AS400_SETTLED_READS", "1")
    driver = PaintingTerminalDriver(HEADER_SCREEN, [PAGE_1, PAGE_2], {0: PAGE_1_HALF_DRAWN})
    text = capture_order("880005", driver, page_wait=0)

    assert "END OF ORDER" in text  # it "succeeds"
    assert "ITEM 3" not in text  # and it is short by one line


def test_the_header_is_awaited_too_so_the_search_screen_is_never_taken_for_one(monkeypatch):
    # Reading too early after typing would hand the SEARCH screen to the checks
    # below, which would call it an order view and press F5 on it.
    monkeypatch.setenv("AS400_WAIT_FOR_SETTLED", "1")
    driver = PaintingTerminalDriver(
        "O R D E R  I N Q U I R Y\nOrder Number: 880005\nBill ACME",
        ["ITEM 1\nEND OF ORDER"],
        {},
    )
    text = capture_order("880005", driver, page_wait=0)
    assert "Bill ACME" in text
    assert driver.keys == ["f6", "f5"]


def test_the_deadline_is_wall_clock_not_a_count_of_polls(monkeypatch):
    # The old loop added up poll intervals while each re-read cost far more than
    # one, so the timeout meant whatever the read happened to cost that month.
    monkeypatch.setenv("AS400_WAIT_FOR_SETTLED", "1")
    monkeypatch.setenv("AS400_REFRESH_DEADLINE", "0")
    driver = LaggyTerminalDriver(ORDER_HEADER_SCREEN, ["ITEMS", "ITEMS"], lag=100)
    with pytest.raises(CaptureError):
        capture_order("880009", driver, page_wait=0, reuse_header=False)


def test_lag_is_still_tolerated_without_skipping_a_page(monkeypatch):
    monkeypatch.setenv("AS400_WAIT_FOR_SETTLED", "1")
    items1, items2 = "ITEM 1\nITEM 2", "ITEM 3\nEND OF ORDER"
    driver = LaggyTerminalDriver(ORDER_HEADER_SCREEN, [items1, items2], lag=2)
    text = capture_order("880009", driver, page_wait=0, reuse_header=False)
    for chunk in ("ITEM 1", "ITEM 2", "ITEM 3", "END OF ORDER"):
        assert chunk in text


class LaggyTerminalDriver:
    """Models a 5250 terminal: copy_screen() returns the CURRENT page, which only
    changes after F5/ENTER. With lag>0 the screen stays stale for `lag` reads after
    a transition, simulating a not-yet-refreshed screen (the source of skipped
    items when the old loop paged forward on a stale copy)."""

    def __init__(self, header, item_pages, lag=0, precheck=READY):
        self.header = header
        self.item_pages = list(item_pages)
        self.lag = lag
        self.precheck = precheck
        self._did_precheck = False
        self.cur = header
        self._pending = None
        self._stale_left = 0
        self.item_idx = -1
        self.keys = []
        self.typed = None

    def focus(self):
        pass

    def launch(self):
        pass

    def type_text(self, t):
        self.typed = t

    def key(self, name):
        name = name.lower()
        assert name in KEY_CODES, f"MochaDriver cannot press {name!r} — see KEY_CODES"
        self.keys.append(name)
        if name == "f5":
            self.item_idx = 0
            self._transition(self.item_pages[0])
        elif name == "enter":
            self.item_idx += 1
            nxt = (
                self.item_pages[self.item_idx] if self.item_idx < len(self.item_pages) else self.cur
            )
            self._transition(nxt)

    def _transition(self, new):
        self._pending = new
        self._stale_left = self.lag

    def copy_screen(self):
        if not self._did_precheck:
            self._did_precheck = True
            return self.precheck
        if self._pending is not None:
            if self._stale_left > 0:
                self._stale_left -= 1
                return self.cur  # stale: previous page still on screen
            self.cur = self._pending
            self._pending = None
        return self.cur


def test_paging_waits_for_refresh_so_no_items_are_skipped():
    # Two item pages; the screen lags one read behind on each transition. The old
    # loop would copy the stale page, see no marker, and ENTER again — skipping the
    # second page. The fixed loop waits for the real page before paging.
    items1 = "  O R D E R   I N Q U I R Y\n Order Number: 880009\n ITEM ONE\n ITEM TWO"
    items2 = "  O R D E R   I N Q U I R Y\n Order Number: 880009\n ITEM THREE\n END OF ORDER"
    driver = LaggyTerminalDriver(ORDER_HEADER_SCREEN, [items1, items2], lag=1)
    text = capture_order("880009", driver, page_wait=0, poll_interval=0.001, refresh_timeout=0.05)

    assert "ITEM ONE" in text and "ITEM TWO" in text
    assert "ITEM THREE" in text  # the page that used to get skipped
    assert _has_end_marker(text)
    assert driver.keys == ["f6", "f5", "enter"]  # exactly one ENTER for two pages


def test_paging_raises_when_screen_never_advances():
    items1 = "  O R D E R   I N Q U I R Y\n Order Number: 880009\n ITEM ONE"  # no marker
    driver = LaggyTerminalDriver(ORDER_HEADER_SCREEN, [items1, items1], lag=100)
    with pytest.raises(CaptureError):
        capture_order("880009", driver, page_wait=0, poll_interval=0.001, refresh_timeout=0.01)


def test_rejects_wrong_view_without_looping():
    # Ready at pre-check, but after typing we land on a menu (order doesn't exist):
    # bail out after the header, never press F5.
    driver = FakeDriver([READY, "MAIN MENU\n1. Inventory\n2. Customers\n3. Selection"])
    with pytest.raises(CaptureError):
        capture_order("880013", driver, page_wait=0)
    assert driver.keys == ["f6"]  # F6 only; no F5, no ENTER loop


# Search screen showing the rejection for a not-yet-registered order number.
INVALID_ORDER_SCREEN = """                            O R D E R   I N Q U I R Y
 Order Number:                              Account Number:
 Invalid Order Number, REENTER"""


def test_is_invalid_order_detects_message():
    assert _is_invalid_order(INVALID_ORDER_SCREEN)
    assert _is_invalid_order("...  I n v a l i d  O r d e r  N u m b e r , REENTER")
    assert not _is_invalid_order(ORDER_HEADER_SCREEN)


def test_invalid_order_number_stops_without_paging():
    # After typing a number that isn't a real order yet, AS400 shows 'Invalid Order
    # Number, REENTER'. Capture must stop (so the scanner retries it later), never F5.
    driver = FakeDriver([READY, INVALID_ORDER_SCREEN])
    with pytest.raises(CaptureError):
        capture_order("999999", driver, page_wait=0)
    assert driver.keys == ["f6"]  # fresh search only; no F5/ENTER paging


def test_capture_aborts_before_typing_when_disconnected():
    # Pre-check sees a dead session → raise immediately, never touch the keyboard.
    driver = FakeDriver(["Cannot connect to host 47.22.32.213 , port 23"])
    with pytest.raises(AS400Disconnected):
        capture_order("880013", driver, page_wait=0)
    assert driver.keys == []
    assert driver.typed is None


def test_capture_aborts_before_typing_when_not_logged_in():
    driver = FakeDriver(["Sign On\nUser . . .\nPassword . . ."])
    with pytest.raises(AS400ManualLoginRequired):
        capture_order("880013", driver, page_wait=0)
    assert driver.keys == []
    assert driver.typed is None


def test_login_macro_replays_steps_in_order():
    driver = FakeDriver()
    run_login(driver, step_wait=0)
    # Default macro: ROMAN, TAB, STOU, ENTER, ENTER, 3, ENTER
    assert driver.actions == [
        ("text", "ROMAN"),
        ("key", "tab"),
        ("text", "STOU"),
        ("key", "enter"),
        ("key", "enter"),
        ("text", "3"),
        ("key", "enter"),
    ]


def test_login_supports_custom_steps_and_wait():
    driver = FakeDriver()
    run_login(driver, login_steps=[("text", "USER"), ("wait", 0), ("key", "enter")], step_wait=0)
    assert driver.actions == [("text", "USER"), ("key", "enter")]


# --- classify_screen ----------------------------------------------------------


def test_classify_disconnected_from_real_error():
    # The exact message the user reported when the host is down.
    assert classify_screen("Cannot connect to host 47.22.32.213 , port 23") == STATE_DISCONNECTED


@pytest.mark.parametrize(
    "text",
    ["Connection refused", "Session ended", "DISCONNECTED", "the connection timed out"],
)
def test_classify_disconnected_variants(text):
    assert classify_screen(text) == STATE_DISCONNECTED


def test_classify_order_screens():
    assert classify_screen("O R D E R  I N Q U I R Y") == STATE_ORDER_INQUIRY
    assert classify_screen("ORDER NUMBER: ____") == STATE_ORDER_SEARCH


def test_classify_login_and_unknown():
    assert classify_screen("Sign On\nPassword . . .") == STATE_LOGIN
    assert classify_screen("MAIN MENU\n1. Inventory") == STATE_UNKNOWN
    assert classify_screen("") == STATE_UNKNOWN


def test_classify_real_login_flow_screens():
    assert classify_screen(SIGN_ON_SCREEN) == STATE_LOGIN
    assert classify_screen(MESSAGE_SCREEN) == STATE_MESSAGE
    # The menu lists "03. Order Inquiry" but must NOT be read as an order view.
    assert classify_screen(MENU_SCREEN) == STATE_MENU


def test_classify_real_order_screens_are_ready():
    # All three real ORDER INQUIRY screens (empty search, header, items) are ready.
    assert classify_screen(ORDER_SEARCH_SCREEN) == STATE_ORDER_INQUIRY
    assert classify_screen(ORDER_HEADER_SCREEN) == STATE_ORDER_INQUIRY
    assert classify_screen(ORDER_ITEMS_END_SCREEN) == STATE_ORDER_INQUIRY
    # The items page carries the stop marker.
    assert _has_end_marker(ORDER_ITEMS_END_SCREEN)


def test_capture_full_flow_with_real_screens():
    # pre-check (search) → type number → header → F5 → items page with END OF ORDER.
    driver = FakeDriver([ORDER_SEARCH_SCREEN, ORDER_HEADER_SCREEN, ORDER_ITEMS_END_SCREEN])
    text = capture_order("880009", driver, page_wait=0)
    assert driver.typed == "880009"
    assert driver.keys == ["f6", "f5"]  # fresh search, switch to items, marker on first page
    assert "EXPLORER A2 17 2025 GLOSS BLAC" in text
    assert _has_end_marker(text)


def test_classify_disconnected_wins_over_stale_order_text():
    # A dead session showing leftover order text must still read as disconnected.
    assert classify_screen("ORDER NUMBER\nCannot connect to host, port 23") == STATE_DISCONNECTED


# --- bootstrap_session (connect) ---------------------------------------------


class StatefulDriver(FakeDriver):
    """FakeDriver where copy_screen() always returns the same current screen."""

    def __init__(self, screen):
        super().__init__()
        self.screen = screen

    def copy_screen(self):
        return self.screen


def test_bootstrap_raises_when_disconnected_without_typing():
    driver = StatefulDriver("Cannot connect to host 47.22.32.213 , port 23")
    with pytest.raises(AS400Disconnected):
        bootstrap_session(driver, launch_wait=0, step_wait=0)
    assert driver.actions == []  # never replayed the login macro into a dead screen


def test_bootstrap_skips_login_when_already_logged_in():
    driver = StatefulDriver("ORDER NUMBER: ____")
    state = bootstrap_session(driver, launch_wait=0, step_wait=0)
    assert state == STATE_ORDER_SEARCH
    assert driver.actions == []  # no re-login


def test_every_key_the_flow_presses_has_a_real_key_code():
    # F7 was missing (2026-09-02): the recovery written against the operator's
    # F6·F6·F7 recipe could never run. Presses are asserted through the fakes now,
    # but this states the contract directly.
    for name in ("enter", "tab", "f5", "f6", "f7"):
        assert name in KEY_CODES
    with pytest.raises(ValueError):
        MochaDriver(app_name="Mocha TN5250").key("f99")


def test_bootstrap_unknown_screen_tries_the_operator_way_out_three_times():
    # An unrecognized screen is no longer an immediate give-up: F6·F6·F7 is the
    # operator's own way back to the SALESN menu from anywhere (Rafael 2026-09-01),
    # and it gets THREE tries before giving up (Rafael 2026-09-02: "se puede
    # reintentar hasta 3 veces antes de rendirse en caso de atascamiento").
    # This screen never changes, so it still ends asking for a human — the point
    # is that it stops, rather than hammering keys at a terminal nobody watches.
    driver = StatefulDriver("MAIN MENU\n1. Inventory\n2. Customers")
    with pytest.raises(AS400ManualLoginRequired):
        bootstrap_session(driver, launch_wait=0, step_wait=0)
    assert driver.keys == ["f6", "f6", "f7"] * 3
    assert driver.typed is None


def test_the_retry_count_is_retunable_without_a_deploy(monkeypatch):
    # Every change to the watchdog costs a trip to Bay 2, so the count is read at
    # call time: a .env edit and a restart is enough to make it one again.
    monkeypatch.setenv("AS400_UNSTICK_TRIES", "1")
    driver = StatefulDriver("MAIN MENU\n1. Inventory\n2. Customers")
    with pytest.raises(AS400ManualLoginRequired):
        bootstrap_session(driver, launch_wait=0, step_wait=0)
    assert driver.keys == ["f6", "f6", "f7"]


def test_bootstrap_unsticks_an_unknown_screen_back_to_the_order_view():
    # Unknown screen → F6·F6·F7 lands on the menu → 3 → order search.
    screens = iter(["SOME OTHER PROGRAM", MENU_SCREEN, READY])
    driver = FakeDriver()
    driver.copy_screen = lambda: next(screens)
    assert bootstrap_session(driver, launch_wait=0, step_wait=0) == STATE_ORDER_SEARCH
    assert driver.keys[:3] == ["f6", "f6", "f7"]


def test_bootstrap_never_hammers_the_dead_end_message_screen():
    # 'ADDITIONAL MESSAGE INFORMATION': no key works, only a re-login escapes it.
    # Trying F6·F6·F7 here would be pressing keys into a screen that cannot answer.
    driver = StatefulDriver(ADDL_MSG_SCREEN)
    with pytest.raises(AS400ManualLoginRequired):
        bootstrap_session(driver, launch_wait=0, step_wait=0)
    assert driver.keys == []


def test_customer_display_is_classified_and_exited_with_f7():
    assert classify_screen(CUSTOMER_DISPLAY_SCREEN) == STATE_CUSTOMER_DISPLAY
    screens = iter([CUSTOMER_DISPLAY_SCREEN, MENU_SCREEN, READY])
    driver = FakeDriver()
    driver.copy_screen = lambda: next(screens)
    assert bootstrap_session(driver, launch_wait=0, step_wait=0) == STATE_ORDER_SEARCH
    assert driver.keys[0] == "f7"  # EXIT, per the screen's own legend


def test_stock_inquiry_is_classified_and_the_daemon_walks_out_of_it():
    # Both forms of the screen are recognized, so the operator leaving the
    # terminal parked on either one no longer reads as `unknown`.
    assert classify_screen(STOCK_INQUIRY_SCREEN) == STATE_STOCK_INQUIRY
    assert classify_screen(STOCK_NOTES_SCREEN) == STATE_STOCK_INQUIRY

    screens = iter([STOCK_INQUIRY_SCREEN, MENU_SCREEN, READY])
    driver = FakeDriver()
    driver.copy_screen = lambda: next(screens)
    assert bootstrap_session(driver, launch_wait=0, step_wait=0) == STATE_ORDER_SEARCH
    # One key, not the F6·F6·F7 sweep: both forms print Cmd7 EXIT in their own
    # legend, so a recognized screen leaves by the door it advertises.
    assert driver.keys[0] == "f7"


def test_stock_inquiry_carries_the_fields_the_catalog_backfill_reads():
    # The fixture is the contract: if a future capture changes these labels, the
    # parser that reads them has to change with it, and this says so out loud.
    screen = STOCK_INQUIRY_SCREEN
    assert "Stock Number: 03 3933 BK" in screen  # verifies we landed on the SKU we asked for
    assert "Description:  CODA S2 L16 2026 GLOSS BLACK" in screen
    assert "B-Bike/P-Part: B" in screen
    assert "Weight:    36" in screen
    # No carton dimensions on this screen — the tape measure is not replaceable.
    assert "Length" not in screen and "Height" not in screen


def test_the_notes_screen_cannot_be_told_apart_by_the_title():
    """The trap this fixture exists for.

    Cmd10 NOTES repaints the SAME title as the stock detail, so a marker built
    on "STOCKINQUIRY" would classify both as the same screen — and one carries
    every field we go there for while the other carries none. A parser landing
    on NOTES believing it is on the detail would read `Weight` as absent instead
    of as "I am not where I think I am", and write a bike's weight from a screen
    that never had one.

    The discriminator has to be a FIELD, not the title. This test says so in a
    way that survives whoever writes classify_screen next.
    """
    title = "S T O C K   I N Q U I R Y"
    assert title in STOCK_INQUIRY_SCREEN and title in STOCK_NOTES_SCREEN

    # Both know which SKU they are about; only the detail screen labels the name
    # and carries the numbers.
    assert "Stock Number: 03 3933 BK" in STOCK_INQUIRY_SCREEN
    assert "Stock Number: 03 3933 BK" in STOCK_NOTES_SCREEN
    for field in ("Description:", "Weight:", "B-Bike/P-Part:", "On Hand"):
        assert field in STOCK_INQUIRY_SCREEN, field
        assert field not in STOCK_NOTES_SCREEN, field

    # The full catalogue name is on both, so NOTES is a second place to read it.
    assert "CODA S2 L16 2026 GLOSS BLACK" in STOCK_NOTES_SCREEN


def test_full_menu_still_classifies_as_the_menu():
    # Ten options instead of four — the markers must not depend on the short list.
    assert classify_screen(FULL_MENU_SCREEN) == STATE_MENU


def test_bootstrap_runs_login_then_verifies_order_screen():
    # Login screen first, then the macro lands us on the order-search screen.
    screens = iter(["Sign On\nPassword", "ORDER NUMBER: ____"])
    driver = FakeDriver()
    driver.copy_screen = lambda: next(screens)
    state = bootstrap_session(driver, launch_wait=0, step_wait=0)
    assert state == STATE_ORDER_SEARCH
    # The login macro WAS replayed (we were on the sign-on screen).
    assert ("text", "ROMAN") in driver.actions


def test_bootstrap_raises_if_login_does_not_reach_order_screen():
    # After the login macro the view is still unknown, every unstick attempt is
    # spent on it, and it stays unknown → a human is needed. The screen no longer
    # runs out: the retries are what is being tested, not the fixture's length.
    screens = iter(["Sign On\nPassword"])
    driver = FakeDriver()
    driver.copy_screen = lambda: next(screens, "MAIN MENU")
    with pytest.raises(AS400ManualLoginRequired):
        bootstrap_session(driver, launch_wait=0, step_wait=0)


def test_bootstrap_navigates_full_login_flow():
    # sign-on → Message Display → SALESN menu → order search, each step verified.
    screens = iter([SIGN_ON_SCREEN, MESSAGE_SCREEN, MENU_SCREEN, READY])
    driver = FakeDriver()
    driver.copy_screen = lambda: next(screens)
    state = bootstrap_session(driver, launch_wait=0, step_wait=0)
    assert state == STATE_ORDER_SEARCH
    # Login macro ran, the Message Display was dismissed, and "3" picked Order Inquiry.
    assert ("text", "ROMAN") in driver.actions
    assert ("text", "3") in driver.actions


def test_bootstrap_navigates_from_menu_only():
    # Already past login, sitting on the SALESN menu: just pick 3 → order search.
    screens = iter([MENU_SCREEN, READY])
    driver = FakeDriver()
    driver.copy_screen = lambda: next(screens)
    state = bootstrap_session(driver, launch_wait=0, step_wait=0)
    assert state == STATE_ORDER_SEARCH
    assert ("text", "ROMAN") not in driver.actions  # no re-login
    assert driver.actions == [("text", "3"), ("key", "enter")]


# --- VOID order routes to the 'ADDITIONAL MESSAGE INFORMATION' screen (F6 recover) ---


def test_message_info_screen_detector():
    assert _is_message_info_screen(ADDL_MSG_SCREEN)
    assert not _is_message_info_screen("O R D E R  I N Q U I R Y\nITEM 1")
    assert not _is_message_info_screen(MESSAGE_SCREEN)  # the Press-Enter one is different


def test_void_message_screen_as_header_presses_f6_and_skips():
    driver = FakeDriver([READY, ADDL_MSG_SCREEN])
    with pytest.raises(OrderVoidSkip):
        capture_order("880150", driver, page_wait=0)
    # Initial F6 (new search) + the recovery F6 on the message screen. No F5/ENTER.
    assert driver.keys == ["f6", "f6"]


def test_void_message_screen_after_f5_presses_f6_and_skips():
    driver = FakeDriver([READY, "O R D E R  I N Q U I R Y\nHEADER", ADDL_MSG_SCREEN])
    with pytest.raises(OrderVoidSkip):
        capture_order("880151", driver, page_wait=0)
    # F6 (search) → F5 (items) → F6 (recover from the dead-end message screen).
    assert driver.keys == ["f6", "f5", "f6"]


# --- VOID prevention: skip on the header BEFORE F5 (never enter the dead screen) ---


def test_void_order_detector():
    assert _is_void_order(VOID_HEADER)
    assert _is_void_order("Account Number:   VOID")
    assert not _is_void_order(ORDER_HEADER_SCREEN)  # a normal order
    assert not _is_void_order("Bill AVOID COLLISIONS LLC")  # 'VOID' inside a word, once


def test_void_header_skips_before_pressing_f5():
    driver = FakeDriver([READY, VOID_HEADER])
    with pytest.raises(OrderVoidSkip):
        capture_order("880138", driver, page_wait=0)
    # Initial F6 (search) + recovery F6. Crucially NO F5 — we never trigger the
    # dead-end message screen.
    assert driver.keys == ["f6", "f6"]
    assert "f5" not in driver.keys


# ── the watchdog's own typing must not read as the operator ──────────────────


def test_a_script_that_types_stamps_our_own_input(monkeypatch):
    # copy_screen sends Cmd+A and Cmd+C from inside its own AppleScript, several
    # times a minute. Stamping only in key()/type_text() missed all of them, and
    # the scanner kept reading its own reads as somebody at the keyboard.
    import as400_capture as m

    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": ""})())
    m._last_self_input = 0.0
    d = m.MochaDriver()
    d._osascript('tell application "System Events" to keystroke "a" using command down')
    assert m.seconds_since_self_input() < 1.0


def test_a_script_that_only_reads_does_not_stamp(monkeypatch):
    # Asking which window is frontmost posts no event, so it must not look like
    # one — or the gate would never open.
    import as400_capture as m

    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": ""})())
    m._last_self_input = 0.0
    before = m.seconds_since_self_input()
    d = m.MochaDriver()
    d._osascript('tell application "System Events" to get name of first process')
    assert m.seconds_since_self_input() >= before


def test_when_one_f7_does_not_reach_the_menu_it_walks_the_operators_way_out():
    """11 sep 2026, de noche: la barrida del fin de semana se paró en seco con
    `mismatch: F7 didn't land on the SALESN menu`, una y otra vez, con el
    terminal contestando perfectamente (`terminal=ok` en el heartbeat).

    Un solo F7 y 0,6 s era una suposición optimista dentro del camino que existe
    para ser cuidadoso. Ir de la búsqueda de órdenes al menú es un repintado de
    página entera, y si aun así no llega, existe la salida del operador —
    F6·F6·F7— que ya está probada desde cualquier pantalla.
    """
    import as400_capture

    ORDER_SEARCH = "Order Number:            Account Number:\nAlpha Search:"
    MENU = "SALESN OPTIONS\n READY FOR OPTION"
    STOCK = (
        "S T O C K   I N Q U I R Y\n"
        "  Stock Number: 03 3933 BK   B-Bike/P-Part: B   Model Year: 2025\n"
        "  Description:  CODA S2 L16 2026 GLOSS BLACK\n"
        "  Weight:    36\n"
    )
    keys = []
    # La primera lectura ve la búsqueda; el F7 suelto no mueve nada (sigue la
    # búsqueda); tras el F6·F6·F7 aparece el menú, y de ahí el flujo normal.
    screens = iter([ORDER_SEARCH, ORDER_SEARCH, MENU, STOCK, STOCK])

    class D:
        def key(self, k):
            keys.append(k)

        def type_text(self, t):
            keys.append(f"type:{t}")

        def copy_screen(self):
            return next(screens)

    out = as400_capture.capture_stock_inquiry(
        "03-3933BK", D(), page_wait=0, step_wait=0, read_fn=lambda: next(screens)
    )
    assert "CODA S2" in out
    assert keys[:4] == ["f7", "f6", "f6", "f7"]


def test_the_wait_for_a_page_is_not_the_wait_between_two_keys():
    """El mismo error, en su segunda casa, y costó la barrida del 12 sep dos veces.

    Ir del menú a Order Inquiry es un repintado de página entera y se le daban
    0,6 s (`step_wait`), así que el bucle releía el menú que acababa de dejar,
    gastaba sus tres intentos y se rendía con el terminal justo donde debía
    estar. `step_wait` es el hueco ENTRE las teclas de un gesto (el F6·F6 de un
    unstick); lo que se espera a que llegue una pantalla es `page_wait`.
    """
    import as400_capture

    MENU = "SALESN OPTIONS\n READY FOR OPTION"
    SEARCH = "Order Number:            Account Number:\nAlpha Search:"
    waits = []
    real_sleep = as400_capture.time.sleep

    class D:
        def key(self, k):
            pass

        def type_text(self, t):
            pass

        def copy_screen(self):
            return MENU

    # El menú primero, la búsqueda después de que el ENTER haya tenido su tiempo.
    screens = iter([MENU, SEARCH])
    try:
        as400_capture.time.sleep = lambda s: waits.append(s)
        out = as400_capture.return_to_order_search(
            D(), step_wait=0.6, page_wait=9.0, read_fn=lambda: next(screens)
        )
    finally:
        as400_capture.time.sleep = real_sleep

    assert out == SEARCH
    # 0.6 entre el "3" y el ENTER; 9.0 esperando a que la página llegue.
    assert waits == [0.6, 9.0]


def test_giving_up_says_which_screens_it_saw():
    """«No pude volver» es la misma frase para un terminal en el menu, en un
    detalle de stock y en la orden de otro — y el arreglo es distinto en cada
    caso. Nombrar las pantallas es lo que convierte el heartbeat en un
    diagnostico (12 sep 2026, tras adivinar tres veces)."""
    import as400_capture

    STOCK = "S T O C K   I N Q U I R Y\n  Stock Number: 03 3933 BK\n  Weight:  36\n"

    class D:
        def key(self, k):
            pass

        def type_text(self, t):
            pass

    with pytest.raises(as400_capture.AS400ManualLoginRequired) as e:
        as400_capture.return_to_order_search(D(), step_wait=0, page_wait=0, read_fn=lambda: STOCK)
    assert "saw:" in str(e.value)
    assert as400_capture.STATE_STOCK_INQUIRY in str(e.value)


def test_order_inquiry_is_already_home():
    """`saw: menu → order_inquiry → menu`, dicho por el heartbeat el 12 sep.

    Teclear 3 desde el menu aterriza en Order Inquiry. Exigir la pantalla de
    busqueda trataba esa llegada como desconocida, hacia F6·F6·F7 de vuelta al
    menu, tecleaba 3 otra vez, y quemaba sus tres intentos en un baile de dos
    pasos con el terminal en casa las tres veces. Ready es lo que el escaner
    puede trabajar, que es lo que dice `_READY_STATES`.
    """
    import as400_capture

    MENU = "SALESN OPTIONS\n READY FOR OPTION"
    INQUIRY = "Order Number: 881546   Account Number: 0010495 00\n Bill TO"
    screens = iter([MENU, INQUIRY])
    keys = []

    class D:
        def key(self, k):
            keys.append(k)

        def type_text(self, t):
            keys.append(f"type:{t}")

    out = as400_capture.return_to_order_search(
        D(), step_wait=0, page_wait=0, read_fn=lambda: next(screens)
    )
    assert out == INQUIRY
    assert keys == ["type:3", "enter"]  # ni un F6 de vuelta al menu


def test_the_blind_cmd7_between_two_lookups_also_waits_for_the_page():
    """La tercera casa del mismo error. Cmd7 repinta una pagina entera y dormia
    0,6 s, asi que el siguiente SKU se tecleaba sobre un detalle que aun no se
    habia ido — y aterrizaba en el formulario NOTES. Medido el 12 sep: rafagas
    de tres a 4 s y un tropiezo de 45-180 s, 89 SKUs/hora en vez de ~900."""
    import as400_capture

    waits = []
    real_sleep = as400_capture.time.sleep

    class D:
        def key(self, k):
            pass

    try:
        as400_capture.time.sleep = lambda s: waits.append(s)
        as400_capture.return_to_search(D(), step_wait=0.6, page_wait=7.0)
    finally:
        as400_capture.time.sleep = real_sleep

    assert waits == [7.0]


def test_a_blank_search_form_means_as400_has_no_such_number():
    """«Sin campos» son DOS pantallas y durante un dia las confundi en una.

    El formulario NOTES (§2.12b) trae el Stock Number en su cabecera; el de
    BUSQUEDA vuelve en blanco, y eso es lo que AS400 devuelve cuando el numero
    no existe. Llamarlas igual costo la barrida de las partes: las bicis tenian
    un puñado de numeros muertos, el catalogo de partes esta lleno, y cada uno
    se apartaba media hora en vez de marcarse inexistente. Cero lecturas en
    veinte minutos.
    """
    import as400_capture

    BUSQUEDA_EN_BLANCO = (
        "                      S T O C K   I N Q U I R Y\n  Stock Number:                \n"
    )
    NOTES = (
        "                      S T O C K   I N Q U I R Y\n"
        "                                             (Cmd7-Exit)\n"
        "  Stock Number: 03 3933 BK      CODA S2 L16 2026 GLOSS BLACK\n"
    )

    class D:
        def key(self, k):
            pass

        def type_text(self, t):
            pass

    # En blanco → el numero no existe, y se marca para no volver a pedirlo.
    with pytest.raises(as400_capture.StockSkuNotFound) as blank:
        as400_capture.capture_stock_inquiry(
            "30-0323",
            D(),
            page_wait=0,
            step_wait=0,
            read_fn=lambda: BUSQUEDA_EN_BLANCO,
            on_search_screen=True,
        )
    # Sigue en el buscador: quien llama puede teclear el siguiente sin salir (3 dic 2026).
    assert blank.value.blank_form is True

    # Con numero pero sin campos → es NOTES, y eso sí es un tropiezo nuestro.
    with pytest.raises(as400_capture.StockScreenMismatch):
        as400_capture.capture_stock_inquiry(
            "03-3933BK",
            D(),
            page_wait=0,
            step_wait=0,
            read_fn=lambda: NOTES,
            on_search_screen=True,
        )


def test_cmd7_can_be_checked_when_somebody_is_looking():
    """El Cmd7 va a ciegas en produccion. Esta comprobacion existe para los
    tests y para el dia que alguien quiera verificarlo a mano.

    Historia, porque la medicion importa: el 12 sep atribui a este Cmd7 unos
    intervalos de 29 s que veia una de cada tres veces, y añadi una lectura de
    confirmacion en produccion. El ritmo EMPEORO (12,2 s de media a 13,4) y la
    distribucion lo desmintio — 24 intervalos rapidos, 13 de 29 s y NINGUNO en
    medio. Si la suposicion fallara habria intermedios. Los 29 s eran descubrir
    un SKU que AS400 no tiene. Revertido.
    """
    import as400_capture

    BUSQUEDA = "S T O C K   I N Q U I R Y\n  Stock Number:\n"
    OTRA = "SALESN OPTIONS\n READY FOR OPTION"

    class D:
        def key(self, k):
            pass

    assert as400_capture.return_to_search(D(), page_wait=0, read_fn=lambda: BUSQUEDA) is True
    assert as400_capture.return_to_search(D(), page_wait=0, read_fn=lambda: OTRA) is False


def test_a_screen_without_fields_is_not_automatically_the_notes_form():
    """El mensaje afirmaba «es la pantalla de NOTES» sobre una deducción que este
    código no puede hacer: sabe que hay número de stock y que no hay campos, y
    eso admite más de una causa. Además enseña el número que ve, que es lo que
    distingue un color de 3 letras recortado de una pantalla de notas."""
    import inspect

    import as400_capture

    src = inspect.getsource(as400_capture)
    assert "Landed on the STOCK INQUIRY NOTES form" not in src
    assert "with no readable fields; the screen shows" in src


def test_mocha_driver_has_new_window():
    driver = MochaDriver()
    executed = []
    driver._osascript = lambda s: executed.append(s)
    driver.new_window()
    assert any('keystroke "n" using command down' in s for s in executed)


def test_capture_order_detects_session_closed_when_search_screen_empty():
    driver = FakeDriver([READY, ORDER_SEARCH_SCREEN])
    with pytest.raises(AS400SessionClosed) as exc:
        capture_order("881310", driver, page_wait=0)
    assert "did not appear in the order search screen" in str(exc.value)


def test_capture_order_detects_session_closed_when_sign_on_screen():
    driver = FakeDriver([READY, SIGN_ON_SCREEN])
    with pytest.raises(AS400SessionClosed) as exc:
        capture_order("881310", driver, page_wait=0)
    assert "Sign On screen" in str(exc.value)


def test_capture_order_detects_session_closed_when_mismatched_order_number():
    driver = FakeDriver([READY, ORDER_HEADER_SCREEN])
    with pytest.raises(AS400SessionClosed) as exc:
        capture_order("881310", driver, page_wait=0)
    assert "screen shows #880009" in str(exc.value)


def test_restart_as400_session_flow():
    class FakeRecoveryDriver:
        def __init__(self):
            self.events = []
            self._screens = [
                ORDER_SEARCH_SCREEN,  # copy_screen on previous_window (dead window)
                SIGN_ON_SCREEN,  # new window starts at Sign On
                MESSAGE_SCREEN,  # Message Display
                MENU_SCREEN,  # SALESN Options
                READY,  # Order Inquiry search form
            ]

        def new_window(self):
            self.events.append("cmd+n")

        def previous_window(self):
            self.events.append("ctrl+shift+tab")

        def next_window(self):
            self.events.append("ctrl+tab")

        def close_window(self):
            self.events.append("cmd+w+enter")

        def focus(self):
            pass

        def launch(self):
            self.events.append("launch")

        def copy_screen(self, steps=()):
            return self._screens.pop(0) if self._screens else ORDER_SEARCH_SCREEN

        def key(self, name):
            self.events.append(f"key:{name}")

        def type_text(self, text):
            self.events.append(f"type:{text}")

    drv = FakeRecoveryDriver()
    state = restart_as400_session(drv, dead_screen=ORDER_SEARCH_SCREEN, launch_wait=0, step_wait=0)
    assert state in ("order_search", "order_inquiry")
    assert "cmd+n" in drv.events
    assert "ctrl+shift+tab" in drv.events
    assert "cmd+w+enter" in drv.events
    assert "type:ROMAN" in drv.events


def test_capture_order_fails_fast_on_empty_search_without_f5():
    driver = FakeDriver([READY, ORDER_SEARCH_SCREEN])
    with pytest.raises(AS400SessionClosed):
        capture_order("881310", driver, page_wait=0)
    assert "f5" not in driver.keys
