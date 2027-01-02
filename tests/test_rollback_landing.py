"""A rewind's reply names the last line shown where the game landed."""
from format_helpers import patch_text_interface
from vnflight import navigation_handlers
import re
from types import SimpleNamespace as NS

import pytest

from test_shim_static import load_shim_functions
from test_transport_recovery import shim_client  # noqa: F401 (fixture)
from vnflight import format as vnflight_format


class ControlFlow(BaseException):
    pass


class Entry:
    """A rollback log entry: a unique identifier, and whether it counted a checkpoint."""
    serial = 0

    def __init__(self, legacy=False):
        Entry.serial += 1
        if legacy:
            # 6.99.4: no identifier, and checkpoint is the counted flag.
            self.checkpoint = False
        else:
            self.identifier = ('generation', Entry.serial)
            self.hard_checkpoint = False


class Story:
    """The engine side of a playthrough: log entries, steps and rollbacks."""

    def __init__(self, legacy=False):
        self.legacy = legacy
        self.ns = load_shim_functions(
            '_vnf_note_story_mark', '_vnf_rollback_landing', '_vnf_rollback_log_snapshot',
            '_vnf_story_shown_before', '_vnf_count_entry_interaction', namespace=dict(
                _VNF_CONTROL_EXCEPTIONS=(ControlFlow,), _VNF_NATIVE_DICT_TYPE=dict,
                _VNF_NATIVE_LIST_TYPE=list, _vnf_stringify=lambda value: None if value is None else str(value)))
        self.startup = False  # The splashscreen running.
        self.ns['_vnf_in_engine_startup'] = lambda: self.startup
        self.log = NS(log=[], current=None)
        self.context = NS(rollback=True)
        self.ns['renpy'].game = NS(log=self.log, context=lambda: self.context)
        self.ns['renpy'].store = NS(main_menu=False)
        self.ns['_vnf_pause_is_timed'] = lambda record: bool(record.get('timed'))
        self.runtime = self.ns['_vnf_runtime']
        self.runtime.rollback_serial = 0
        self.shown = {}  # id(entry): the say lines, requests and screen texts it published

    def begin(self, counted=True, interacted=True):
        """log.begin: the next statement gets its own entry. The statement
        before it ended with a checkpoint, or (counted=False) with an
        interaction that set none: a typing pause. With interacted=False the
        checkpoint was the game's own renpy.checkpoint(), with no interaction."""
        if self.log.current is not None and interacted:
            self.interact()
        if self.log.current is not None and counted:
            self.checkpoint()
        entry = Entry(self.legacy)
        self.log.log.append(entry)
        self.log.current = entry
        return entry

    def interact(self):
        """An interaction starts under the entry running now (ui.interact)."""
        self.ns['_vnf_count_entry_interaction'](self.context)

    def checkpoint(self, entry=None):
        entry = entry or self.log.current
        setattr(entry, 'checkpoint' if self.legacy else 'hard_checkpoint', True)

    def publish(self, event, request=False):
        if request or event.get('type') in ('dialogue', 'narration', 'screen_text'):
            self.shown.setdefault(id(self.log.current), []).append((event, request))
        self.ns['_vnf_note_story_mark'](event, request)

    def say(self, text, who=None):
        self.begin()
        if who:
            self.publish(dict(type='dialogue', character=who, text=text))
        else:
            self.publish(dict(type='narration', text=text))

    def panel(self, *rows):
        self.publish(dict(type='screen_content', overlay_texts=list(rows)))

    def counted(self, entry):
        return getattr(entry, 'checkpoint' if self.legacy else 'hard_checkpoint')

    def rollback(self, checkpoints=1):
        """The engine's rollback, through the shim's log hook, then the landing.
        The restored statement then shows its line, menu or screen again (a
        screen its first text), as the real shim publishes it after the
        landing."""
        self.interact()  # The rewind came during an interaction.
        snapshot = self.ns['_vnf_rollback_log_snapshot'](self.log)
        logged = list(self.log.log)
        while self.log.log:
            entry = self.log.log.pop()
            if self.counted(entry):
                checkpoints -= 1
            if checkpoints <= 0:
                break
        while self.log.log and not self.counted(self.log.log[-1]):
            self.log.log.pop()  # Greedy: back to just after the last checkpoint.
        # rollback_core's own entry, then the restored statement's.
        self.log.current = None
        for _entry in range(2):
            entry = Entry(self.legacy)
            self.log.log.append(entry)
            self.log.current = entry
        self.runtime.rollback_serial += 1
        self.runtime.rollback_observed_serial = self.runtime.rollback_serial
        self.runtime.rollback_log_snapshot = (self.runtime.rollback_serial, snapshot)
        self.runtime.story_mark_panel = 'restored'  # As the rollback's timeline reset leaves it.
        self.runtime.story_mark_screen_step = None
        landing = self.ns['_vnf_rollback_landing']()
        self.interact()  # Where the restored story waits.
        removed = [entry for entry in logged if entry not in self.log.log]
        screen = False
        for event, request in self.shown.get(id(removed[0]), ()) if removed else ():
            if event.get('type') == 'screen_text':
                if screen:
                    continue  # What a click changed: the restored screen shows its start.
                screen = True
            self.publish(event, request)
        return landing

    def terminal(self, *rows):
        """Echoes-style rows: a typing pause, then a checkpointed pause; the
        panel is scraped while the row types."""
        shown = []
        for row in rows:
            shown.append(row)
            self.begin()
            self.panel(*shown)
            self.begin(counted=False)
        return shown


def line(what, who=None):
    return dict(who=who, what=what)


def in_play(story):
    """The rows of the record filed under entries of the log in play, in order."""
    keys = [story.ns['_vnf_story_entry_key'](entry) for entry in story.log.log]
    return [mark[1] for mark in story.runtime.story_marks if mark[0] in keys]


@pytest.mark.parametrize('legacy', [False, True])
def test_a_terminal_row_the_restored_step_shows_is_where_it_landed(legacy):
    # The engine history holds only say lines: its last entry was "Deeper.",
    # six rows before the terminal row the game shows after the rewind.
    story = Story(legacy)
    story.say('Deeper.')
    story.panel()
    story.terminal('ALERT', 'Same band.', '[ARIA>] Dr. Voss, the second signal.',
                   '[ARIA>] Encoding scheme identified.')
    assert story.rollback() == dict(line('[ARIA>] Dr. Voss, the second signal.'),
                                    before=line('Same band.'), after=line('[ARIA>] Encoding scheme identified.'))


def test_a_say_line_keeps_its_speaker_and_the_lines_either_side():
    story = Story()
    story.say("We're almost home.", who='Joslyn, King Dowager')
    story.say('...', who='Harper, Signal Officer')
    story.say("I know it's hard.", who='Joslyn, King Dowager')
    story.say('You will learn quickly.', who='Joslyn, King Dowager')
    assert story.rollback(2) == dict(line('...', 'Harper, Signal Officer'),
                                     before=line("We're almost home.", 'Joslyn, King Dowager'),
                                     after=line("I know it's hard.", 'Joslyn, King Dowager'))


def echoes_opening(story):
    """Echoes' start: the boot screen (transitions, a timed pause), then
    renpy.checkpoint() with no interaction, then the first terminal row
    types (a timed pause) and waits for a click."""
    story.begin()  # The boot screen; its timed pause.
    story.panel()  # The first panel is the baseline.
    story.begin(counted=False)  # The terminal shows: a transition.
    story.begin(counted=False)  # renpy.checkpoint() ...
    story.begin(interacted=False)  # ... with no interaction; the row types.
    story.panel('SYSTEM BOOT... OK')
    story.begin(counted=False)  # Typed; the pause that waits.


def test_a_checkpoint_without_an_interaction_does_not_stop_the_restored_story():
    # Echoes: a rewind on the first terminal row passes the game's own
    # checkpoint before it. After a rollback, timed pauses and transitions
    # pass at once, so the game runs on to the same row's waiting pause; the
    # reply named no line although the screen showed the same row.
    story = Story()
    echoes_opening(story)
    assert story.rollback() == line('SYSTEM BOOT... OK')
    # Rewound again from the same place: the restored story re-ran the
    # checkpoint (one entry, no interaction), then waits at the row.
    story.checkpoint(story.log.log[0])
    assert story.rollback() == line('SYSTEM BOOT... OK')


def test_the_first_panel_a_story_opens_holds_new_rows():
    # Echoes, manual profile: the terminal's first scrape already showed
    # "SYSTEM BOOT... OK" and was taken as a restored baseline, so the row
    # was never filed. A rewind from the next row, back onto it, named no
    # landing line although the screen showed it.
    story = Story()
    story.begin()  # The boot screen; its timed pause.
    story.begin(counted=False)  # The terminal shows: a transition.
    story.begin(counted=False)  # renpy.checkpoint() ...
    story.begin(interacted=False)  # ... with no interaction; the row types.
    story.panel('SYSTEM BOOT... OK')  # The first panel this story shows.
    story.begin(counted=False)  # Typed; the pause that waits.
    story.begin()  # The next row types.
    story.panel('SYSTEM BOOT... OK', 'ARIA v4.2.1')
    story.begin(counted=False)
    assert story.rollback() == dict(line('SYSTEM BOOT... OK'), after=line('ARIA v4.2.1'))
    # The restored panel is the baseline: it adds no row.
    story.panel('SYSTEM BOOT... OK')
    assert [mark[1]['what'] for mark in story.runtime.story_marks].count('SYSTEM BOOT... OK') == 2


def test_a_loaded_entry_not_seen_running_still_ends_the_step():
    # From another run's save the shim cannot tell a renpy.checkpoint() from
    # a line that waited: such an entry ends the step, as before.
    story = Story()
    loaded = [story.begin(), story.begin(interacted=False)]
    story.begin(interacted=False)
    story.runtime.story_loaded_unknown = [entry.identifier for entry in loaded]
    story.runtime.story_interactions = {}
    story.publish(dict(type='narration', text='After the load.'))
    story.say('Now.')
    assert story.rollback(2) is None


def test_a_step_whose_row_was_published_later_names_nothing():
    # A fast pause: its row reached a reply only with the next step's scrape.
    story = Story()
    story.say('Before.')
    story.panel()
    story.begin()
    story.begin()  # The row typed and checkpointed here, unscraped.
    story.begin()
    story.panel('Late row.')
    story.say('After.')
    story.say('Now.')
    assert story.rollback(3) is None


def test_a_decision_without_a_row_lands_after_the_last_row_before_it():
    story = Story()
    story.say('The waveform pulses.')
    story.begin()
    story.publish(dict(type='choice_request', id='menu'), request=True)
    story.say('She pulls up the logs.')
    story.say('Code does not lie.')
    assert story.rollback(2) == dict(line('The waveform pulses.'), after=line('She pulls up the logs.'))
    # The context line is not the menu's own row: it stays filed where it was,
    # and the restored menu files its request (a decision) again when it is shown.
    assert in_play(story) == [line('The waveform pulses.'), None]


def test_a_menu_caption_is_its_own_row():
    story = Story()
    story.say('Calibration again.', who='Dr. Chen')
    story.begin()
    story.publish(dict(type='narration', text='Should I tell him?', menu_caption=True))
    story.publish(dict(type='choice_request', id='menu'), request=True)
    story.say('No. A signal.', who='Elara')
    assert story.rollback() == dict(line('Should I tell him?'), before=line('Calibration again.', 'Dr. Chen'),
                                     after=line('No. A signal.', 'Elara'))


def test_a_caption_carried_by_the_menu_request_is_the_menus_row():
    # The prompt travels inside the choice request, not as narration.
    story = Story()
    story.say('What?', who='Dr. Chen')
    story.begin()
    story.publish(dict(type='choice_request', id='menu', full_items=[
        dict(label='How much do I tell him?', is_caption=True), dict(label='Everything.', is_caption=False)]),
        request=True)
    story.say('Everything.', who='Elara')
    assert story.rollback() == dict(line('How much do I tell him?'), before=line('What?', 'Dr. Chen'),
                                    after=line('Everything.', 'Elara'))


def test_rewinding_to_the_same_line_again_quotes_the_line_before_it():
    # The restored say line is published again after its landing: it was
    # filed twice and the next rewind quoted it as its own predecessor.
    story = Story()
    story.say('A.')
    story.say('B.')
    story.say('C.')
    expected = dict(line('B.'), before=line('A.'), after=line('C.'))
    assert story.rollback() == expected
    story.say('C.')
    assert story.rollback() == expected
    assert [row['what'] for row in in_play(story)] == ['A.', 'B.']


@pytest.mark.parametrize('twice', ['reissued', 'said_and_requested', 'rewound_again'])
def test_a_menu_caption_shown_once_is_quoted_once(twice):
    # Echoes: "Should I tell him?" was quoted as the line before and as the
    # landing line. One showing of the caption reached the record twice: a
    # reissued request, the caption said and carried by its request, or the
    # restored menu after an earlier rewind to it.
    caption = 'Should I tell him?'
    request = dict(type='choice_request', id='menu', full_items=[
        dict(label=caption, is_caption=True), dict(label='Tell him.', is_caption=False)])
    story = Story()
    story.say('The calibration issue again?', who='Marcus')
    story.begin()
    if twice == 'said_and_requested':
        story.publish(dict(type='narration', text=caption, menu_caption=True))
    story.publish(request, request=True)
    if twice == 'reissued':
        story.publish(dict(request, id='menu-2'), request=True)
    story.say('Tell him.', who='Elara')
    expected = dict(line(caption), before=line('The calibration issue again?', 'Marcus'),
                    after=line('Tell him.', 'Elara'))
    assert story.rollback() == expected
    if twice == 'rewound_again':
        story.say('Tell him.', who='Elara')
        assert story.rollback() == expected


def test_a_line_the_game_showed_twice_in_a_row_stays_twice():
    story = Story()
    story.say('Knock.')
    story.say('Knock.')
    story.say('Who is there?')
    assert story.rollback() == dict(line('Knock.'), before=line('Knock.'), after=line('Who is there?'))


def test_a_rewind_onto_a_called_screen_quotes_its_first_text_not_a_clicks_result():
    # A called screen is one statement: a click in place (Buy) adds no log
    # entry, and the rewind restores the screen's start, where nothing was bought.
    story = Story()
    story.say('The merchant waves you over.')
    story.begin()
    story.publish(dict(type='screen_text', texts=['Gold: 50', 'Potion - 10 gold']))
    story.publish(dict(type='screen_text', texts=['Gold: 40', 'You bought a potion.']))
    story.say('You step back onto the road.')
    expected = dict(line('Potion - 10 gold'), before=line('Gold: 50'),
                    after=line('You step back onto the road.'))
    assert story.rollback() == expected
    # The restored screen shows its start again; buying again adds no row.
    story.publish(dict(type='screen_text', texts=['Gold: 40', 'You bought a potion.']))
    story.say('You step back onto the road.')
    assert story.rollback() == expected


def test_the_landing_row_stays_with_the_restored_step_for_the_next_rewind():
    story = Story()
    story.say('Deeper.')
    story.panel()
    shown = story.terminal('ALERT', '[ARIA>] Dr. Voss.', '[ARIA>] Encoding.')
    assert story.rollback()['what'] == '[ARIA>] Dr. Voss.'
    # Rows of the removed steps are out of play; the restored panel is the
    # baseline, not new rows.
    story.panel(*shown[:2])
    assert [row['what'] for row in in_play(story)] == ['Deeper.', 'ALERT', '[ARIA>] Dr. Voss.']
    # Played on: the next row is new again; rewinding to the restored step names its row.
    story.begin()
    story.panel(*shown)
    assert story.rollback() == dict(line('[ARIA>] Dr. Voss.'), before=line('ALERT'),
                                    after=line('[ARIA>] Encoding.'))


def test_a_stale_or_unchanged_panel_adds_no_row_and_a_rolling_one_adds_its_new_rows():
    story = Story()
    story.begin()
    story.panel()  # The first panel seen is the baseline.
    story.panel('A', 'B')
    story.panel('A')           # A stale, shorter scrape.
    story.panel('A', 'B')      # Unchanged.
    story.panel('B', 'C', 'D')  # The panel scrolled: C and D are new.
    story.panel('E')           # Cleared and written again.
    assert [mark[1]['what'] for mark in story.runtime.story_marks] == ['A', 'B', 'C', 'D', 'E']


def test_rows_outside_a_rollback_context_or_at_the_title_are_not_story():
    story = Story()
    story.begin()
    story.context.rollback = False
    story.publish(dict(type='narration', text='A menu screen line.'))
    story.context.rollback = True
    story.ns['renpy'].store.main_menu = True
    story.publish(dict(type='narration', text='Title text.'))
    # A blocking overlay owns its text; it is no story row.
    story.ns['renpy'].store.main_menu = False
    story.publish(dict(type='screen_content', overlay_texts=['Panel.'], overlay_active=True))
    assert story.ns.get('story_marks') is None


def test_splash_rows_are_not_story():
    # Echoes: the splashscreen's row stayed filed as story, so a rewind on
    # the new game's first line said the reach was spent mid-story.
    story = Story()
    story.begin()
    story.startup = True
    story.publish(dict(type='screen_text', texts=['Aethon Systems presents']))
    story.startup = False
    story.say('SYSTEM BOOT... OK')
    assert [mark[1] for mark in story.runtime.story_marks] == [line('SYSTEM BOOT... OK')]
    assert story.ns['_vnf_story_shown_before']() is False


@pytest.mark.parametrize('loaded, shown_before', [
    # A save of the story's first step, from another run: nothing before it.
    (['first'], False),
    # A save this process made: the rows before it are its own story.
    (['shared', 'first'], True),
])
def test_a_load_counts_only_the_rows_of_the_loaded_log(loaded, shown_before):
    ns = load_shim_functions('_vnf_reset_timeline_state', '_vnf_story_shown_before', namespace={
        '_vnf_clear_active_request': lambda: None, '_VNF_NATIVE_LIST_TYPE': list})
    entries = {name: NS(identifier=name) for name in ('shared', 'played', 'first')}
    marks = [('shared', line('Shared.')), ('played', line('Played on.')), ('played', None)]
    ns['_vnf_runtime'].story_marks = list(marks)
    ns['_vnf_runtime'].story_interactions = {'shared': 1, 'played': 2}
    log = [entries[name] for name in loaded]
    ns['renpy'].game = NS(log=NS(log=log, current=log[-1]))
    ns['_vnf_reset_timeline_state']('load')
    # The record is kept: a later load of a save that holds 'played' quotes it.
    assert ns['_vnf_runtime'].story_marks == marks
    assert ns['_vnf_story_shown_before']() is shown_before
    # So are the noted interactions; the loaded entries this process did not
    # see interact are unknown.
    assert ns['_vnf_runtime'].story_interactions == {'shared': 1, 'played': 2}
    assert set(ns['_vnf_runtime'].story_loaded_unknown) == {'first'}


def test_a_published_row_is_quoted_as_shown_and_shortened():
    story = Story()
    story.begin()
    story.publish(dict(type='screen_text', texts=['  Two   words  ', 'x' * 400, '']))
    rows = [mark[1] for mark in story.runtime.story_marks]
    assert rows[0] == line('Two words') and len(rows[1]['what']) == 300 and len(rows) == 2


def test_only_the_reported_rollback_uses_its_log_snapshot():
    story = Story()
    story.say('One.')
    story.say('Two.')
    story.say('Three.')
    snapshot = story.ns['_vnf_rollback_log_snapshot'](story.log)
    # Two rollbacks observed together: the earlier one's report names nothing
    # and leaves the snapshot to the later one.
    story.runtime.rollback_log_snapshot = (5, snapshot)
    story.runtime.rollback_observed_serial = 4
    assert story.ns['_vnf_rollback_landing']() is None
    assert story.runtime.rollback_log_snapshot == (5, snapshot)
    story.log.log[-2:] = []
    story.log.current = story.log.log[-1]
    story.runtime.rollback_observed_serial = 5
    assert story.ns['_vnf_rollback_landing']()['what'] == 'Two.'
    assert story.runtime.rollback_log_snapshot is None
    # No snapshot (the log hook did not see this rollback): nothing named.
    story.runtime.rollback_log_snapshot = (4, None)
    assert story.ns['_vnf_rollback_landing']() is None


@pytest.mark.parametrize("load_an_earlier_save", [False, True])
@pytest.mark.parametrize("at_menu", [True, False])
def test_landing_uses_only_the_restored_branch(load_an_earlier_save, at_menu):
    import copy
    story = Story()
    story.say("We reached the crossroads.", who="Guide")
    story.begin()
    story.publish(dict(type="choice_request", id="route_saved"), request=True)
    saved = copy.deepcopy(story.log.log)
    if load_an_earlier_save:
        story.say("The northern bridge collapsed.", who="Scout")
        # A load restores the saved log's stable entry identifiers. The
        # per-process marks survive; the timeline's panel baseline resets.
        story.log.log = saved
        story.log.current = saved[-1]
        story.runtime.story_mark_panel = 'restored'
        story.publish(dict(type="choice_request", id="route_restored"), request=True)
    if at_menu:
        story.begin()
        story.publish(dict(type="choice_request", id="route"), request=True)
    else:
        story.say("Your map is ready.")
    story.say("We followed the southern road.")
    landing = story.rollback()
    assert landing is not None
    assert landing["what"] == ("We reached the crossroads." if at_menu else "Your map is ready."), landing
    assert (landing.get("before") or {}).get("what") != "The northern bridge collapsed.", landing
    # Rows the loaded save shares are quoted; the abandoned branch's never are.
    if not at_menu:
        assert landing["before"] == line("We reached the crossroads.", "Guide")
    assert landing["after"] == line("We followed the southern road.")


def test_rows_under_entries_the_log_no_longer_holds_are_not_quoted():
    # The engine pruned the log's oldest entries: their rows give no context.
    story = Story()
    story.say("Long ago.")
    story.say("Here.")
    story.say("Now.")
    del story.log.log[0]
    assert story.rollback() == dict(line("Here."), after=line("Now."))


def test_rows_before_the_running_step_mean_the_story_went_on_before_it():
    story = Story()
    shown_before = story.ns['_vnf_story_shown_before']
    assert shown_before() is False
    story.say('Line one.')
    assert shown_before() is False
    story.say('Line two.')
    assert shown_before() is True
    # Rewound back to line one: line two's rows left with its step.
    story.rollback()
    assert shown_before() is False


def test_the_rolled_back_notice_names_the_landing_line(monkeypatch):
    text = vnflight_format._timeline_boundary_text(dict(type='game_resumed', reason='rollback',
        landed_after=dict(who=None, what='Your maid is not able to save you.')))
    assert text == '[Game rolled back; the last line shown where it landed: "Your maid is not able to save you."]'
    named = vnflight_format._timeline_boundary_text(dict(type='game_resumed', reason='rollback',
        landed_after=dict(who='Joslyn', what='Come.')))
    assert named.endswith('landed: Joslyn: "Come."]')
    # Without a readable line the notice stays as it was.
    plain = vnflight_format._timeline_boundary_text(dict(type='game_resumed', reason='rollback'))
    assert plain.startswith('[Game rolled back: the following scene')


@pytest.mark.parametrize('story', [False, True])
def test_a_rewind_reply_points_to_the_screen_only_when_nothing_was_read(monkeypatch, story):
    """The rolled-back notice is itself a story row; only page text counts."""
    from vnflight.format import build_wait_data, format_wait_text
    patch_text_interface(monkeypatch, ['mcp'])
    events = [dict(type='game_resumed', reason='rollback', _seq=1)]
    if story:
        events.append(dict(type='narration', text='A fork in the road.', _seq=2))
    data = build_wait_data(events)
    data['playback_status'] = dict(pause_reason='held_for_advance')
    guidance = format_wait_text(data, fmt='json')['pacing_guidance']
    assert guidance.startswith('The rewind landed here')
    assert ('screenshot()' in guidance) is not story
    # A notice that quotes the landing line showed what is there.
    events[0]['landed_after'] = dict(who=None, what='Back here.')
    data = build_wait_data(events)
    data['playback_status'] = dict(pause_reason='held_for_advance')
    assert 'screenshot()' not in format_wait_text(data, fmt='json')['pacing_guidance']


def test_text_before_the_rollback_is_not_the_landing_page(monkeypatch):
    from vnflight.format import build_wait_data, format_wait_text
    patch_text_interface(monkeypatch, ['mcp'])
    data = build_wait_data([dict(type='narration', text='The abandoned page.', _seq=1),
                            dict(type='game_resumed', reason='rollback', _seq=2)])
    data['playback_status'] = dict(pause_reason='held_for_advance')
    assert 'screenshot()' in format_wait_text(data, fmt='json')['pacing_guidance']


def rewind_session(statement, entries):
    from test_preference_ledger import preference_session
    ns, _prefs, _persistent = preference_session()
    position = dict(statement=statement, entries=entries)
    ns['renpy'].game.context = lambda: NS(current=position['statement'])
    ns['renpy'].game.log = NS(log=[None] * position['entries'], current=None)
    ns['renpy'].exports.in_fixed_rollback = lambda: False
    ns.setdefault('_VNF_NATIVE_DICT_TYPE', dict)
    return ns, position


def test_the_hold_reports_the_verdict_its_rollback_recorded():
    # The defeat page: the last checkpoint runs straight back to the page.
    ns, _position = rewind_session(('epilogue.rpy', 1, 18), 129)
    ns['_vnf_runtime'].rewind_hold = dict(context=None, claimed=True, nonce='rewind-1', returned=True)
    status = ns['_vnf_playback_status']()
    assert status['pause_reason'] == 'held_for_advance' and status.get('rewind_returned') is True
    ns['_vnf_runtime'].rewind_hold = dict(context=None, claimed=True, nonce='rewind-2', returned=False)
    assert ns['_vnf_playback_status']().get('rewind_returned') is None


def test_the_hold_names_the_rewind_command_it_belongs_to():
    ns, _position = rewind_session(('epilogue.rpy', 1, 18), 128)
    ns['_vnf_runtime'].rewind_hold = dict(context=None, claimed=True, origin=None, nonce='rewind-7', serial=3)
    status = ns['_vnf_playback_status']()
    assert status['rewind_nonce'] == 'rewind-7' and status['rewind_hold'] == 3
    ns['_vnf_runtime'].rewind_hold = dict(context=None, claimed=True, origin=None, nonce=None, serial=4)
    assert 'rewind_nonce' not in ns['_vnf_playback_status']()


@pytest.mark.parametrize('hold', [None, object(), dict(context=None, claimed=True, origin=None)])
def test_without_an_agent_rewind_origin_nothing_is_reported(hold):
    ns, _position = rewind_session(('epilogue.rpy', 1, 18), 128)
    ns['_vnf_runtime'].rewind_hold = hold
    assert ns['_vnf_playback_status']().get('rewind_returned') is None


def test_the_reply_says_rewinding_again_goes_no_further(monkeypatch):
    from vnflight.format import format_wait_text
    patch_text_interface(monkeypatch, ['mcp'])
    returned = format_wait_text(dict(playback_status=dict(pause_reason='held_for_advance', rewind_returned=True)),
                                fmt='json')['pacing_guidance']
    assert returned.startswith('This rewind came back to where it started')
    assert 'saves()' in returned and 'load()' in returned
    moved = format_wait_text(dict(playback_status=dict(pause_reason='held_for_advance', rewind_returned=False)),
                             fmt='json')['pacing_guidance']
    assert moved.startswith('The rewind landed here')


def test_the_rolled_back_notice_shows_the_lines_either_side():
    text = vnflight_format._timeline_boundary_text(dict(type='game_resumed', reason='rollback',
        landed_after=dict(who='Joslyn', what='Come.', before=dict(who=None, what='The hall is quiet.'),
                          after=dict(who='Joslyn', what='Sit.'))))
    assert text.splitlines() == [
        '[Game rolled back. The last lines shown, > where it landed; the line after it was shown before the rewind:]',
        '  "The hall is quiet."',
        '> Joslyn: "Come."',
        '  Joslyn: "Sit."']
    # Only the line before: no claim about a following line.
    text = vnflight_format._timeline_boundary_text(dict(type='game_resumed', reason='rollback',
        landed_after=dict(who='Joslyn', what='Come.', before=dict(who=None, what='Quiet.'))))
    assert text.splitlines() == ['[Game rolled back. The last lines shown, > where it landed:]',
                                 '  "Quiet."', '> Joslyn: "Come."']


def test_a_callers_wait_releases_the_rewind_hold_and_the_landing_read_keeps_it(monkeypatch):
    from vnflight import handlers, read_handlers
    sent = []
    monkeypatch.setattr(read_handlers, '_run_transport_bounded_command',
                        lambda ctx, name, params, **kw: sent.append((name, kw)) or {'success': True})
    reason = ['held_for_advance']
    ctx = NS(client=NS(state=lambda: dict(game_state=dict(playback_status=dict(
        pause_reason=reason[0], rewind_hold=7)))))
    handlers._release_rewind_hold(ctx)
    assert sent == [('release_rewind_hold', {'hold': 7})]
    for reason[0] in (None, 'fixed_rollback', 'dialogue_links'):
        handlers._release_rewind_hold(ctx)
    assert len(sent) == 1


def held_state(serial=7):
    return dict(game_state=dict(playback_status=dict(pause_reason='held_for_advance', rewind_hold=serial)))


def test_the_release_is_bounded_and_its_state_read_private():
    import time
    from vnflight import handlers
    reads, commands = [], []

    def state(timeout=None):
        reads.append((timeout, getattr(client, '_private_state_read', False)))
        return held_state()

    def command(name, _deadline=None, **args):
        commands.append((name, _deadline, args))
        return dict(released=False)
    client = NS(state=state, command=command)
    start = time.monotonic()
    handlers._release_rewind_hold(NS(client=client))
    assert [(name, args) for name, _deadline, args in commands] == [('release_rewind_hold', {'hold': 7})]
    assert start < commands[0][1] <= start + 2.1
    assert len(reads) == 1 and 0 < reads[0][0] <= 2.1 and reads[0][1]


@pytest.mark.parametrize('params', [
    dict(_public_wait=True, _result_deadline=-1.0),  # Relative to now: already expired.
    dict(_public_wait=True, timeout=0)])
def test_an_expired_or_zero_timeout_wait_resumes_nothing(monkeypatch, params):
    import time
    from vnflight import handlers
    observed = []

    class ReachedOrdinaryWait(Exception):
        pass

    def stop_after_preflight(*args):
        raise ReachedOrdinaryWait()
    from vnflight import wait_handlers as _wait_handlers
    monkeypatch.setattr(_wait_handlers, '_preemptible_on_events', stop_after_preflight)
    client = NS(state=lambda **kw: observed.append('state') or held_state(),
                command=lambda name, **kw: observed.append(name) or dict(released=True))
    params = dict(params)
    if '_result_deadline' in params:
        params['_result_deadline'] += time.monotonic()
    with pytest.raises(ReachedOrdinaryWait):
        handlers.handle_wait(NS(client=client, hooks=NS(on_event=None)), params)
    assert observed == []


def release_session():
    ns, _position = rewind_session(('owned.rpy', 1, 1), 8)
    ns.update(_vnf_client=NS(push_event=lambda row: receipts.append(row)), _vnf_receipt=lambda **kw: kw)
    receipts = []
    return load_shim_functions('_vnf_cmd_release_rewind_hold', '_vnf_release_rewind_hold',
                               '_vnf_rewind_hold_serial', namespace=ns), receipts


def test_a_wait_releases_only_the_hold_it_saw():
    from vnflight import handlers
    ns, receipts = release_session()
    rt = ns['_vnf_runtime']
    old, new = dict(context=None, claimed=True, serial=1), dict(context=None, claimed=True, serial=2)

    def command(name, **args):
        args.pop('_deadline', None)
        rt.rewind_hold = new  # A second rewind lands between the state read and delivery.
        ns['_vnf_cmd_release_rewind_hold'](name, args)
        return dict(success=True, released=receipts[-1]['released'])
    rt.rewind_hold = old
    handlers._release_rewind_hold(NS(client=NS(state=lambda **kw: held_state(1), command=command)))
    assert rt.rewind_hold is new and receipts[-1]['released'] is False
    ns['_vnf_cmd_release_rewind_hold']('release_rewind_hold', {'hold': 2})
    assert rt.rewind_hold is None and receipts[-1]['released'] is True


def test_the_hold_takes_the_players_own_auto_forward_and_gives_it_back():
    ns, _receipts = release_session()
    ns['vnf_player'].auto_advance = False
    prefs = ns['renpy'].game.preferences
    prefs.afm_enable, prefs.afm_time = True, 15
    woken = []
    ns['renpy'].restart_interaction = lambda: woken.append(True)
    hold = dict(context=None, claimed=True, serial=3)
    ns['_vnf_runtime'].rewind_hold = hold
    ns['_vnf_pref_sync_auto_advance']()
    assert prefs.afm_enable is False and not woken
    ns['_vnf_cmd_release_rewind_hold']('release_rewind_hold', {'hold': 3})
    # The player's setting is back, and the idle line is woken to time it.
    assert prefs.afm_enable is True and prefs.afm_time == 15 and woken == [True]


def test_a_hold_keeps_a_pause_the_player_made_over_agent_auto_forward():
    # Hybrid play: the agent turned auto-forward on, the human paused it in
    # the game's preferences; a rewind landing and its release keep the pause.
    ns, _receipts = release_session()
    ns['vnf_player'].auto_advance = True
    ns['vnf_player'].allow_user_override = True
    ns['_vnf_effective_dialogue_advance_mode'] = lambda: 'afm'
    ns['_vnf_compute_afm_time'] = lambda: 6
    prefs = ns['renpy'].game.preferences
    sync = ns['_vnf_pref_sync_auto_advance']
    sync(explicit=True)
    assert prefs.afm_enable is True
    prefs.afm_enable = False  # The human pauses it.
    sync()
    assert prefs.afm_enable is False
    ns['_vnf_runtime'].rewind_hold = dict(context=None, claimed=True, serial=5)
    sync()
    assert prefs.afm_enable is False
    ns['_vnf_cmd_release_rewind_hold']('release_rewind_hold', {'hold': 5})
    assert prefs.afm_enable is False
    # Without the pause, the release resumes the agent's auto-forward.
    sync(explicit=True)
    assert prefs.afm_enable is True
    ns['_vnf_runtime'].rewind_hold = dict(context=None, claimed=True, serial=6)
    sync()
    assert prefs.afm_enable is False
    ns['_vnf_cmd_release_rewind_hold']('release_rewind_hold', {'hold': 6})
    assert prefs.afm_enable is True


def test_releasing_the_hold_wakes_agent_auto_forward():
    ns, _receipts = release_session()
    prefs = ns['renpy'].game.preferences
    woken = []
    ns['renpy'].restart_interaction = lambda: woken.append(True)
    ns['_vnf_effective_dialogue_advance_mode'] = lambda: 'afm'
    ns['vnf_player'].auto_advance = True
    ns['_vnf_runtime'].rewind_hold = dict(context=None, claimed=True, serial=4)
    ns['_vnf_pref_sync_auto_advance']()
    assert prefs.afm_enable is False and not woken
    ns['_vnf_cmd_release_rewind_hold']('release_rewind_hold', {'hold': 4})
    assert prefs.afm_enable is True and woken == [True]


def test_the_hold_status_names_its_rewind():
    ns, _position = rewind_session(('owned.rpy', 1, 1), 8)
    ns['_vnf_runtime'].rewind_hold = dict(context=None, claimed=True, origin=None, serial=5)
    assert ns['_vnf_playback_status']()['rewind_hold'] == 5
    ns['_vnf_runtime'].rewind_hold = None
    assert 'rewind_hold' not in ns['_vnf_playback_status']()


def test_a_returned_rewind_with_nothing_shown_still_points_to_the_screen(monkeypatch):
    from vnflight.format import format_wait_text
    patch_text_interface(monkeypatch, ['mcp'])
    guidance = format_wait_text(dict(playback_status=dict(pause_reason='held_for_advance', rewind_returned=True)),
                                fmt='json')['pacing_guidance']
    assert guidance.startswith('This rewind came back to where it started')
    assert 'screenshot()' in guidance


@pytest.mark.parametrize('auto', [True, False])
def test_the_hold_names_wait_only_when_auto_advance_would_resume(monkeypatch, auto):
    from vnflight.format import format_wait_text
    patch_text_interface(monkeypatch, ['mcp'])
    guidance = format_wait_text(dict(playback_status=dict(pause_reason='held_for_advance',
                                                          auto_advance_requested=auto)), fmt='json')['pacing_guidance']
    assert 'Rewind again to go further back' in guidance
    assert ('return to your current pacing settings' in guidance) is auto
    assert ('waiting alone will not advance it' in guidance) is not auto


def test_a_rewind_that_read_its_landing_does_not_send_the_agent_to_wait(monkeypatch):
    from vnflight import handlers
    monkeypatch.setattr(navigation_handlers, '_undelivered_story_count', lambda ctx, state=None: 2)
    monkeypatch.setattr(navigation_handlers, '_run_transport_bounded_command', lambda ctx, name, params: {'success': True})
    monkeypatch.setattr(navigation_handlers, '_recover_advance_menu_race', lambda ctx, result, params, command_name: result)
    landed = [True]
    monkeypatch.setattr(navigation_handlers, '_read_rewind_landing',
                        lambda ctx, result, params: dict(result, wait={}) if landed[0] else result)
    ctx = NS(client=NS(), hooks=NS(before_action=None, after_command=None), output_format='text')
    result = handlers._handle_story_navigation_command(ctx, {}, tool_name='rewind', command_name='rewind')
    # It says only that the game was ahead: the landing read may have delivered nothing.
    assert 'past what you had received' in result['warning'] and 'to read them' not in result['warning']
    assert 'included' not in result['warning']
    # Without a landing read too: a wait would resume pacing, not read them.
    landed[0] = False
    result = handlers._handle_story_navigation_command(ctx, {}, tool_name='rewind', command_name='rewind')
    assert 'past what you had received' in result['warning'] and 'to read them' not in result['warning']
    # Advance reads them itself; only a failed read leaves the note.
    for waited, noted in ((dict(text='[Guide] Hello.'), False), (dict(error='The bridge is away.'), True)):
        monkeypatch.setattr(navigation_handlers, 'handle_wait', lambda ctx, params, waited=waited: dict(waited))
        result = handlers._handle_story_navigation_command(ctx, {}, tool_name='advance', command_name='advance')
        assert ('story line(s) were waiting' in str(result.get('warning'))) is noted, result


def choice_session(points, current=None, checkpoints=None, lookup=True, logged=(), reach=None):
    """The shim's rewind command with recorded menu points and an engine identifier table."""
    queued, receipts = [], []
    table = dict(checkpoints or {})
    exports = NS(can_rollback=lambda: True)
    if lookup:
        exports.get_identifier_checkpoints = table.get
    ns = load_shim_functions('_vnf_cmd_rewind', '_vnf_last_choice_checkpoints', '_vnf_rewind_to_identifier',
                             '_vnf_choice_out_of_reach_error',
                             '_vnf_note_choice_rollback_point', '_vnf_record_choice_rollback_point',
                             '_vnf_row_records_choice', '_vnf_is_choice_row',
                             '_vnf_is_mapping')
    ns.update(dict(
        _vnf_rewind_refusal_reason=lambda: None, _vnf_command_phase=lambda phase: None,
        _vnf_queue_native_command=lambda name, args, action, kind=None: queued.append(action),
        _vnf_client=NS(push_event=receipts.append), _vnf_receipt=lambda **kw: kw,
        _vnf_refusal=lambda **kw: dict(kw, success=False),
        _vnf_runtime=NS(menu_rollback_points=list(points)), _VNF_NATIVE_LIST_TYPE=list,
        _vnf_is_renpy6=False, Rollback=lambda force: ('rollback', force)))
    rolled = []
    ns['renpy'].exports = exports
    ns['renpy'].game = NS(log=NS(current=NS(identifier=current), rollback_limit=reach,
                                 log=[NS(identifier=identifier, checkpoint=True) for identifier in logged]),
                          context=lambda: NS(rollback=True))
    ns['renpy'].rollback = lambda force, checkpoints: rolled.append((force, checkpoints))
    return ns, queued, receipts, rolled, table


def test_rewind_to_choice_rolls_back_to_the_latest_earlier_menu_in_reach():
    ns, queued, receipts, rolled, table = choice_session(
        ['m1', 'm2', 'm3'], current='m3', checkpoints={'m1': 9, 'm2': 4, 'm3': 1})
    ns['_vnf_cmd_rewind']('rewind', {'to': 'choice', 'nonce': 'n'})
    assert not receipts and len(queued) == 1
    # Counted when it runs: the game may have moved since it was asked.
    table['m2'] = 5
    queued[0]()
    assert rolled == [(False, 5)]


def test_rewind_to_choice_skips_menus_out_of_reach_and_refuses_without_one():
    ns, queued, receipts, rolled, _table = choice_session(['m1', 'm2'], current='x', checkpoints={'m1': 7})
    ns['_vnf_cmd_rewind']('rewind', {'to': 'choice'})
    queued[0]()
    assert rolled == [(False, 7)]
    ns, queued, receipts, _rolled, _table = choice_session(['m1'], current='m1', checkpoints={'m1': 1})
    ns['_vnf_cmd_rewind']('rewind', {'to': 'choice'})
    assert not queued and receipts[-1]['reason'] == 'no_earlier_choice'
    ns, queued, receipts, _rolled, _table = choice_session(['m1'], lookup=False)
    ns['_vnf_cmd_rewind']('rewind', {'to': 'choice'})
    assert not queued and receipts[-1]['reason'] == 'rewind_to_choice_unsupported'
    ns, queued, receipts, _rolled, _table = choice_session([])
    ns['_vnf_cmd_rewind']('rewind', {'to': 'menu'})
    assert not queued and receipts[-1]['reason'] == 'invalid_arguments'
    # A plain rewind is unchanged.
    ns['_vnf_cmd_rewind']('rewind', {})
    assert queued == [('rollback', False)]


def test_a_choice_behind_the_games_rollback_limit_is_not_sent_to_step_back_for():
    # The choice is still in the log, but the game's rollback reach (a
    # block_rollback fence) is spent before it, counted in checkpoints from
    # the log's end as the engine's lookup counts.
    ns, queued, receipts, _rolled, _table = choice_session(
        ['done', 'm1'], current='m1', checkpoints={}, logged=['done', 'a', 'm1'], reach=2)
    ns['_vnf_cmd_rewind']('rewind', {'to': 'choice'})
    error = receipts[-1]['error']
    assert not queued and receipts[-1]['reason'] == 'no_earlier_choice'
    assert 'does not allow rolling back as far as your earlier choices' in error
    # No step count: each counted checkpoint can land back on this line
    # (Long Live the Queen), so a number would promise steps that do not move.
    assert error == ('The game does not allow rolling back as far as your earlier choices. '
                     'Use load() on a save to return further, or continue from here.')
    assert 'step(s)' not in error and '2' not in error
    assert 'one line at a time' not in error
    assert 'Use the CLI `load` command' in error.cli
    # Within the reach but still not found (the engine also omits an entry
    # whose statement no longer resolves): no limit is claimed.
    ns, queued, receipts, _rolled, _table = choice_session(
        ['done', 'm1'], current='m1', checkpoints={}, logged=['done', 'a', 'm1'], reach=5)
    ns['_vnf_cmd_rewind']('rewind', {'to': 'choice'})
    error = receipts[-1]['error']
    assert "Your earlier choice can't be restored here; use rewind() to step back or load() a save." == error
    assert 'does not allow' not in error and 'yet' not in error
    # Only the decision showing now is logged: nothing lies behind a limit.
    ns, queued, receipts, _rolled, _table = choice_session(
        ['m1'], current='m1', checkpoints={}, logged=['a', 'm1'], reach=5)
    ns['_vnf_cmd_rewind']('rewind', {'to': 'choice'})
    assert 'one line at a time' in receipts[-1]['error']
    # A choice no longer in the log (an abandoned branch) is not the game's limit.
    ns, queued, receipts, _rolled, _table = choice_session(
        ['old', 'm1'], current='m1', checkpoints={}, logged=['a', 'm1'], reach=5)
    ns['_vnf_cmd_rewind']('rewind', {'to': 'choice'})
    assert 'one line at a time' in receipts[-1]['error']


def test_rewind_to_choice_counts_back_through_choices_in_reach():
    points = ['m1', 'm2', 'm3', 'm4']
    ns, queued, receipts, rolled, _table = choice_session(
        points, current='m4', checkpoints={'m1': 20, 'm3': 6})  # m2 is out of reach.
    ns['_vnf_cmd_rewind']('rewind', {'to': 'choice', 'count': 2})
    queued[0]()
    assert rolled == [(False, 20)]
    ns['_vnf_cmd_rewind']('rewind', {'to': 'choice', 'count': 3})
    assert len(queued) == 1 and receipts[-1]['reason'] == 'fewer_earlier_choices'
    assert receipts[-1]['reachable'] == 2 and 'Only 2 remembered' in receipts[-1]['error']
    for args in ({'to': 'choice', 'count': 0}, {'to': 'choice', 'count': True}, {'count': 2}, {'count': 1}):
        ns['_vnf_cmd_rewind']('rewind', args)
        assert receipts[-1]['reason'] == 'invalid_arguments', args
    assert len(queued) == 1


def test_decisions_made_are_rewind_points_but_one_choice_interactions_are_not():
    ns, _queued, _receipts, _rolled, _table = choice_session([], current='a')
    note = ns['_vnf_note_choice_rollback_point']
    note(1)  # A forced pick: one selectable choice.
    assert ns['_vnf_runtime'].menu_rollback_points == []
    note(2)
    ns['renpy'].game.log.current = NS(identifier='b')
    note(3)
    ns['renpy'].game.log.current = NS(identifier='a')
    note(2)  # Shown again: it moves to the end.
    assert ns['_vnf_runtime'].menu_rollback_points == ['b', 'a']
    # Outside rollback (a nested context) a decision cannot be returned to.
    ns['renpy'].game.context = lambda: NS(rollback=False)
    ns['renpy'].game.log.current = NS(identifier='c')
    note(2)
    assert ns['_vnf_runtime'].menu_rollback_points == ['b', 'a']


def test_an_accepted_row_is_a_decision_only_when_it_is_one_of_two_or_more_choices():
    ns, _queued, _receipts, _rolled, _table = choice_session([])
    rows = [dict(id='l', type='choice', category='choices', display_label='Continue', screen='panel'),
            dict(id='m', type='choice', category='choices', display_label='Middle', screen='panel'),
            dict(id='r', type='choice', category='choices', display_label='Right', screen='panel', disabled=True),
            # A Return-bound Close the adapter filed under navigation, labelled like a choice.
            dict(id='c', type='choice', category='navigation', display_label='Continue', screen='panel'),
            dict(id='o', type='choice', category='choices', display_label='Away', screen='other')]
    ns['_vnf_runtime']._vnf_current_interactions = rows
    records = ns['_vnf_row_records_choice']
    assert records(rows[0]) and records(rows[1])  # 'Away' is drawn by another screen.
    assert records(rows[3]) is False  # The row itself decides, not its label.
    # Without a category the shim's own typing decides.
    assert ns['_vnf_is_choice_row'](dict(type='choice')) and not ns['_vnf_is_choice_row'](dict(type='nav'))
    rows[1]['disabled'] = rows[4]['disabled'] = True  # One enabled choice: a forced pick.
    assert records(rows[0]) is False


def test_an_adapter_declared_decision_counts_without_leaving_the_shim():
    # A chooser's confirm button after in-place picks: not a choice row, but
    # the adapter declares it the decision a rewind to a choice returns to.
    import ast
    from test_modal_reachability import engine
    from test_shim_static import shim_nodes
    from vnflight.shim_schema import shim_payload_error
    e = engine()
    exec(compile(ast.Module(body=shim_nodes('_vnf_row_records_choice', '_vnf_is_choice_row'),
                            type_ignores=[]), '<shim>', 'exec'), e.ns)
    choices = [dict(index=1, label='Done')]
    actions, context = e.ns['_vnf_build_action_list'](choices, [], [])

    def declare(rows, context):
        for row in rows:
            row['_category'] = 'ui'
            row['_decision_point'] = True
        return rows
    e.ns['_vnf_action_transforms'][:] = [(50, declare)]
    rows = e.ns['_vnf_build_interactions'](e.ns['_vnf_apply_action_transforms'](actions, context))
    done = rows[0]
    assert '_decision_point' not in done
    assert shim_payload_error(dict(type='game_state', interactions=rows)) is None
    assert e.ns['_vnf_row_records_choice'](done) is True
    e.ns['_vnf_runtime']._vnf_decision_point_ids = {}
    assert e.ns['_vnf_row_records_choice'](done) is False


def surface_session():
    ns = load_shim_functions('_vnf_set_interaction_surface', '_vnf_retain_interaction_surface',
                             '_vnf_interaction_surface_snapshot', '_vnf_restore_interaction_surface',
                             namespace=dict(_vnf_runtime=NS(), _VNF_NATIVE_DICT_TYPE=dict,
                                            _VNF_NATIVE_LIST_TYPE=list, _VNF_NATIVE_SET_TYPE=set))
    rows = [dict(id='a'), dict(id='b')]
    ns['_vnf_set_interaction_surface'](rows, {'go': ['a', 'b'], 'done': ['b']},
                                       {'a': 'ref-a', 'b': 'ref-b'}, {'b': True})
    return ns, ns['_vnf_runtime'], rows


def test_filtering_the_published_rows_filters_every_table_keyed_by_them():
    ns, runtime, rows = surface_session()
    ns['_vnf_retain_interaction_surface'](rows[:1])
    assert runtime._vnf_current_interactions == rows[:1]
    assert runtime._vnf_interaction_aliases == {'go': ['a']}
    assert runtime._vnf_interaction_raw_refs == {'a': 'ref-a'}
    assert runtime._vnf_decision_point_ids == {}
    ns['_vnf_set_interaction_surface']([])  # A menu that is no longer current.
    assert (runtime._vnf_interaction_aliases, runtime._vnf_interaction_raw_refs,
            runtime._vnf_decision_point_ids) == ({}, {}, {})


def test_a_resumed_parent_menu_gets_back_its_rows_tables_and_click_bindings():
    ns, runtime, rows = surface_session()
    runtime.action_binding_rows = {'a': 'binding-a', 'b': 'binding-b'}
    saved = ns['_vnf_interaction_surface_snapshot']()
    # The nested menu publishes its own surface and bindings.
    ns['_vnf_set_interaction_surface']([dict(id='c')], {'c': ['c']}, {'c': 'ref-c'})
    runtime.action_binding_rows = {'c': 'binding-c'}
    ns['_vnf_restore_interaction_surface'](saved)
    assert runtime._vnf_current_interactions == rows
    assert runtime._vnf_interaction_aliases == {'go': ['a', 'b'], 'done': ['b']}
    assert runtime._vnf_interaction_raw_refs == {'a': 'ref-a', 'b': 'ref-b'}
    assert runtime._vnf_decision_point_ids == {'b': True}
    assert runtime.action_binding_rows == {'a': 'binding-a', 'b': 'binding-b'}


def test_only_the_surface_helpers_replace_the_published_interaction_tables():
    from test_shim_static import SHIM
    fields = ('_vnf_current_interactions', '_vnf_interaction_aliases',
              '_vnf_interaction_raw_refs', '_vnf_decision_point_ids')
    owners = set()
    current = None
    for line in SHIM.read_text(encoding='utf-8').splitlines():
        match = re.match(r'    (?:def (\w+)|\S)', line)
        if match:
            current = match.group(1)
        if re.search(r'_vnf_runtime\.(%s) = ' % '|'.join(fields), line):
            owners.add(current)
    # None: the runtime's initial empty tables at init.
    assert owners == {None, '_vnf_set_interaction_surface'}, owners


def test_choices_are_counted_by_their_distance_in_the_current_log():
    # Made in the order m1, m2; a load replayed m1 later, so it was noted last.
    ns, queued, _receipts, rolled, _table = choice_session(['m2', 'm1'], current='x',
                                                           checkpoints={'m1': 8, 'm2': 3})
    ns['_vnf_cmd_rewind']('rewind', {'to': 'choice'})
    queued[0]()
    assert rolled == [(False, 3)]


def test_choices_stay_while_the_engine_can_reach_them():
    ns, _queued, _receipts, _rolled, _table = choice_session([])
    for index in range(300):
        ns['renpy'].game.log.current = NS(identifier=index)
        ns['_vnf_note_choice_rollback_point'](2)
    assert ns['_vnf_runtime'].menu_rollback_points == list(range(300))


def test_choices_one_rollback_reaches_count_once():
    ns, queued, receipts, rolled, _table = choice_session(['older', 'newer', 'first'], current='x',
                                                          checkpoints={'first': 5, 'older': 1, 'newer': 1})
    ns['_vnf_cmd_rewind']('rewind', {'to': 'choice', 'count': 2})
    queued[0]()
    assert rolled == [(False, 5)]
    ns['_vnf_cmd_rewind']('rewind', {'to': 'choice', 'count': 3})
    assert receipts[-1]['reason'] == 'fewer_earlier_choices' and receipts[-1]['reachable'] == 2


def test_past_the_bound_unreachable_choices_go_first():
    ns, _queued, _receipts, _rolled, table = choice_session([])
    note = ns['_vnf_note_choice_rollback_point']
    ns['renpy'].game.log.current = NS(identifier='root')
    note(2)
    table['root'] = 9
    for index in range(4200):
        ns['renpy'].game.log.current = NS(identifier=index)
        note(2)
    points = ns['_vnf_runtime'].menu_rollback_points
    assert len(points) == 4096 and points[0] == 'root' and points[-1] == 4199


def test_equal_distances_count_the_newest_choice_first():
    ns, queued, _receipts, rolled, table = choice_session(['early', 'late'], current='x',
                                                          checkpoints={'early': 3, 'late': 3})
    ns['_vnf_rewind_to_identifier'] = lambda identifier: (lambda: rolled.append(identifier))
    ns['_vnf_cmd_rewind']('rewind', {'to': 'choice'})
    queued[0]()
    assert rolled == ['late']


def test_the_rewind_tool_passes_to_choice_and_refuses_other_targets(monkeypatch):
    from vnflight import handlers
    sent = []
    monkeypatch.setattr(navigation_handlers, '_run_transport_bounded_command',
                        lambda ctx, name, params, **kw: sent.append(kw) or {'success': False, 'reason': 'x'})
    ctx = NS(hooks=NS(before_action=None, after_command=None), client=NS())
    monkeypatch.setattr(navigation_handlers, '_undelivered_story_count', lambda ctx: 0)
    handlers.handle_rewind(ctx, {'to': 'choice'})
    handlers.handle_rewind(ctx, {})
    handlers.handle_rewind(ctx, {'to': 'choice', 'count': 3})
    assert sent == [{'to': 'choice'}, {}, {'to': 'choice', 'count': 3}]
    for params in ({'to': 'menu'}, {'count': 2}, {'count': 1}, {'to': 'choice', 'count': 0},
                   {'to': 'choice', 'count': True}, {'to': 'choice', 'count': '2'}):
        assert handlers.handle_rewind(ctx, params)['reason'] == 'invalid_arguments', params
    assert len(sent) == 3


@pytest.mark.parametrize('interface,hint', [('mcp', 'rewind(to="choice", count=2)'),
                                            ('cli', '`rewind --to-choice 2`')])
def test_too_few_choices_names_the_reachable_count_in_the_callers_syntax(monkeypatch, interface, hint):
    from vnflight import handlers
    patch_text_interface(monkeypatch, [interface])
    monkeypatch.setattr(navigation_handlers, '_handle_story_navigation_command', lambda ctx, params, **kw: dict(
        success=False, reason='fewer_earlier_choices', reachable=2,
        error="Only 2 remembered choice(s) are within the game's rollback reach."))
    error = handlers.handle_rewind(None, {'to': 'choice', 'count': 3})['error']
    assert error.startswith('Only 2 remembered') and hint in error


def test_the_mcp_reply_heads_with_how_far_a_rewind_to_a_choice_went(monkeypatch):
    from vnflight import tool_text
    patch_text_interface(monkeypatch, ['mcp'])
    result = dict(success=True, ok=True, confirmed=True, action_outcome='applied', command='rewind',
                  message='Rewound 2 choices back.', wait={}, text='[Game rolled back.]')
    monkeypatch.setattr(tool_text, 'render_tool_result_text', lambda result: '[Game rolled back.]')
    text = tool_text.render_tool_text('rewind', result)
    assert text.startswith('Rewound 2 choices back.') and text.count('Rewound 2 choices back.') == 1
    monkeypatch.setattr(tool_text, 'render_tool_result_text', lambda result: 'Rewound 2 choices back.')
    assert tool_text.render_tool_text('rewind', result).count('Rewound 2 choices back.') == 1


def test_a_rewind_whose_landing_another_reply_delivered_still_names_its_outcome(monkeypatch):
    # Rewinds sent together: one reply reads the landing story, the others
    # carry only the history pointer. Each still says what happened.
    from types import SimpleNamespace
    from vnflight import handlers, tool_text
    patch_text_interface(monkeypatch, ['mcp'])
    monkeypatch.setattr(navigation_handlers, '_handle_story_navigation_command', lambda ctx, params, **kw: dict(
        success=True, ok=True, confirmed=True, execution_applied=True, command='rewind', wait={},
        rewind_history='Story before this point: transcript(before="c1").'))
    result = handlers.handle_rewind(SimpleNamespace(), {})
    text = tool_text.render_tool_text('rewind', result)
    assert text.startswith('Rewound one step.'), text


def test_a_returned_rewind_on_a_choice_screen_says_rewinding_goes_no_further(monkeypatch):
    from vnflight.format import format_wait_text
    patch_text_interface(monkeypatch, ['mcp'])
    for extra in (dict(called_screen=True), {}):
        data = dict(playback_status=dict(pause_reason='held_for_advance', rewind_returned=True, **extra),
                    pending=dict(type='choice', choices=[dict(index=1, label='A'), dict(index=2, label='B')]))
        assert format_wait_text(data, fmt='json')['pacing_guidance'].startswith(
            'This rewind came back to where it started')


def test_an_applied_rewind_to_a_choice_says_how_far_it_went(monkeypatch):
    from vnflight import handlers
    monkeypatch.setattr(navigation_handlers, '_handle_story_navigation_command',
                        lambda ctx, params, **kw: {'success': True, 'ok': True, 'confirmed': True})
    assert handlers.handle_rewind(None, {'to': 'choice'})['message'] == 'Rewound to the last choice you made.'
    assert handlers.handle_rewind(None, {'to': 'choice', 'count': 3})['message'] == 'Rewound 3 choices back.'
    # A plain rewind names its outcome too: when several rewinds are sent
    # together, another reply may carry the landing story.
    assert handlers.handle_rewind(None, {})['message'] == 'Rewound one step.'


@pytest.mark.parametrize('where', ['wait', 'reply'])
def test_a_rewind_that_came_back_claims_no_distance(monkeypatch, where):
    from vnflight import handlers
    status = {'_data': {'playback_status': {'pause_reason': 'held_for_advance', 'rewind_returned': True}}}
    reply = {'success': True, 'ok': True, 'confirmed': True}
    reply.update({'wait': status} if where == 'wait' else status)
    monkeypatch.setattr(navigation_handlers, '_handle_story_navigation_command', lambda ctx, params, **kw: dict(reply))
    for params in ({}, {'to': 'choice'}, {'to': 'choice', 'count': 2}):
        assert 'message' not in handlers.handle_rewind(None, params)


def test_a_reply_read_back_by_its_nonce_claims_no_distance(monkeypatch):
    # The arguments of a read-back need not be the original call's.
    from vnflight import handlers
    monkeypatch.setattr(navigation_handlers, '_handle_story_navigation_command',
                        lambda ctx, params, **kw: {'success': True, 'ok': True, 'confirmed': True})
    assert handlers.handle_rewind(None, {'command_nonce': 'n1'})['message'] == 'Rewound.'
    assert handlers.handle_rewind(None, {'command_nonce': 'n1', 'to': 'choice'})['message'] == 'Rewound.'


def test_cli_rewind_to_choice_sends_the_target(monkeypatch):
    from vnflight import cli
    seen = []
    monkeypatch.setattr(cli, 'handle_tool', lambda ctx, name, params: seen.append(params) or {'success': True})
    parser = cli.build_parser() if hasattr(cli, 'build_parser') else None
    if parser is not None:
        assert parser.parse_args(['rewind', '--to-choice']).to_choice == 1
        assert parser.parse_args(['rewind', '--to-choice', '3']).to_choice == 3
        assert parser.parse_args(['rewind']).to_choice is None
    cli._composite_action(None, NS(wait=False), 'rewind', {'to': 'choice'})
    assert seen == [{'to': 'choice'}]


@pytest.mark.parametrize('tool', ['rewind', 'advance'])
def test_cli_rewind_with_wait_keeps_its_landing_screen(monkeypatch, tool):
    from vnflight import cli
    seen = []
    monkeypatch.setattr(cli, 'handle_tool', lambda ctx, name, params: seen.append(params) or {'success': True})
    cli._composite_action(None, NS(wait=True), tool, {})
    assert ('_screen_deferred' in seen[0]) is (tool != 'rewind')


@pytest.mark.parametrize('landing_read', [True, False])
@pytest.mark.parametrize('command', ['rewind', 'advance'])
def test_cli_wait_never_follows_a_rewind(monkeypatch, command, landing_read):
    # A wait after a rewind would release the landing's hold; when the
    # rewind's own landing read did not arrive, the reply points to state().
    from vnflight import cli
    waits = []
    reply = {'success': True, 'ok': True, 'execution_applied': True}
    if landing_read:
        reply['wait'] = {'ended_by': 'decision'}
    monkeypatch.setattr(cli, 'handle_tool', lambda ctx, name, params, **kw: dict(reply))
    monkeypatch.setattr(cli, '_make_session', lambda *a, **k: type('S', (), {})())
    monkeypatch.setattr(cli, '_save_session', lambda *a, **k: None)
    monkeypatch.setattr(cli, '_emit_cli_result', lambda *a, **k: 0)
    monkeypatch.setattr(cli, '_cli_command_retry_guidance', lambda args, session, result, *a, **k: result)
    monkeypatch.setattr(cli, '_perform_wait', lambda *a, **k: waits.append(a) or 0)
    args = cli.build_parser().parse_args([command, '--wait'])
    {'rewind': cli.cmd_rewind, 'advance': cli.cmd_advance}[command](args, None)
    assert bool(waits) is (command != 'rewind')


@pytest.mark.parametrize('landing_read', [True, False])
def test_a_cli_rewind_without_its_landing_points_to_state(monkeypatch, landing_read):
    from vnflight import cli
    reply = {'success': True, 'ok': True, 'execution_applied': True, 'message': 'Rewound one step.'}
    if landing_read:
        reply['wait'] = {'ended_by': 'decision'}
    emitted = []
    monkeypatch.setattr(cli, 'handle_tool', lambda ctx, name, params, **kw: dict(reply))
    monkeypatch.setattr(cli, '_make_session', lambda *a, **k: type('S', (), {})())
    monkeypatch.setattr(cli, '_save_session', lambda *a, **k: None)
    monkeypatch.setattr(cli, '_emit_cli_result', lambda args, result, **k: emitted.append((result, k)) or 0)
    monkeypatch.setattr(cli, '_cli_command_retry_guidance', lambda args, session, result, *a, **k: result)
    cli.cmd_rewind(cli.build_parser().parse_args(['rewind']), None)
    result, kwargs = emitted[0]
    line = kwargs['lines'].applied(result)
    assert line.startswith('Rewind applied. Rewound one step.')
    assert ('`state`' in line) is (not landing_read), line


def test_a_release_without_the_holds_identity_releases_nothing():
    ns, receipts = release_session()
    hold = dict(context=None, claimed=True, serial=1)
    ns['_vnf_runtime'].rewind_hold = hold
    for args in ({}, {'hold': None}, {'hold': 2}, {'hold': True}, {'hold': 1.0}):
        ns['_vnf_cmd_release_rewind_hold']('release_rewind_hold', args)
        assert ns['_vnf_runtime'].rewind_hold is hold and receipts[-1]['released'] is False


def test_held_player_auto_forward_says_wait_resumes_it(monkeypatch):
    from vnflight.format import format_wait_text
    patch_text_interface(monkeypatch, ['mcp'])
    ns, _receipts = release_session()
    ns['vnf_player'].auto_advance = False
    prefs = ns['renpy'].game.preferences
    prefs.afm_enable, prefs.afm_time = True, 15
    ns['_vnf_runtime'].rewind_hold = dict(context=None, claimed=True, serial=3)
    ns['_vnf_pref_sync_auto_advance']()
    status = ns['_vnf_playback_status']()
    assert status.get('auto_forward_held') is True
    guidance = format_wait_text({'playback_status': status}, fmt='json')['pacing_guidance']
    assert 'return to your current pacing settings' in guidance and 'waiting alone will not advance it' not in guidance
    # Without the player's auto-forward the hold says waiting will not move it.
    ns['_vnf_runtime'].rewind_hold = None
    ns['_vnf_pref_sync_auto_advance']()
    prefs.afm_enable = False
    ns['_vnf_runtime'].rewind_hold = dict(context=None, claimed=True, serial=4)
    ns['_vnf_pref_sync_auto_advance']()
    assert 'auto_forward_held' not in ns['_vnf_playback_status']()



def test_a_restored_called_screen_is_held_for_its_controls_not_an_advance(monkeypatch):
    from vnflight.format import format_wait_text
    patch_text_interface(monkeypatch, ['mcp'])
    # The shim says a called screen waits: advance() would be refused there.
    data = dict(playback_status=dict(pause_reason='held_for_advance', auto_advance_requested=True,
                                     called_screen=True))
    guidance = format_wait_text(data, fmt='json')['pacing_guidance']
    assert guidance.startswith('The restored screen is held') and 'act()' in guidance
    assert 'advance()' not in guidance and 'rewind()' in guidance
    # An adapter's choice screen arrives as screen choices: the same wording.
    data = dict(playback_status=dict(pause_reason='held_for_advance'),
                pending=dict(type='choice', _screen_choices=True))
    assert format_wait_text(data, fmt='json')['pacing_guidance'].startswith('The restored screen is held')
    # A plain held line keeps advance().
    data = dict(playback_status=dict(pause_reason='held_for_advance', auto_advance_requested=True))
    assert format_wait_text(data, fmt='json')['pacing_guidance'].startswith('The rewind landed here')


def test_the_hold_status_says_when_a_called_screen_waits():
    ns, _position = rewind_session(('owned.rpy', 1, 1), 8)
    ns['_vnf_runtime'].rewind_hold = dict(context=None, claimed=True, origin=None, serial=5)
    ns['_vnf_has_transient_custom_screen'] = lambda: 'panel'
    assert ns['_vnf_playback_status']().get('called_screen') is True
    ns['_vnf_has_transient_custom_screen'] = lambda: None
    assert 'called_screen' not in ns['_vnf_playback_status']()


def test_only_rows_the_engine_thread_publishes_are_filed(shim_client):
    import threading
    client = shim_client
    noted = []
    scope = type(client).push_event.__globals__
    scope['_vnf_note_story_mark'] = lambda event, request=False: noted.append((event['type'], request))
    scope.setdefault('_vnf_event_hooks', [])
    client._prepare_event = lambda event: event
    client._post_async = client._queue_post = lambda *args, **kwargs: None
    client.push_event(dict(type='narration', text='Shown.'))
    client.push_event_sync(dict(type='game_resumed'))
    worker = threading.Thread(target=client.push_event, args=(dict(type='narration', text='Elsewhere.'),))
    worker.start()
    worker.join()
    assert noted == [('narration', False), ('game_resumed', False)]


# One statement that shows several lines (a python block, a hub loop written
# in Python): a rollback restarts it at its first line.

def say_in_step(story, text, interactive=True):
    """A say inside the step running now, with or without a click to wait for."""
    story.runtime.say_owner = dict(interactive=interactive, context=story.context)
    try:
        story.publish(dict(type='narration', text=text))
    finally:
        story.runtime.say_owner = None


@pytest.mark.parametrize('legacy', [False, True])
def test_a_statement_that_says_two_lines_lands_on_its_first(legacy):
    story = Story(legacy)
    story.say('Before python.')
    story.begin()
    say_in_step(story, 'Py line one.')
    say_in_step(story, 'Py line two.')
    story.publish(dict(type='choice_request', id='menu'), request=True)
    story.checkpoint()  # Each line's click checkpointed the statement's entry.
    assert story.rollback() == dict(line('Py line one.'), before=line('Before python.'),
                                    after=line('Py line two.'))
    # The marks keep only the line itself: the quote carries who and what.
    assert all(set(mark[1]) <= {'who', 'what', 'waits'} for mark in story.runtime.story_marks if mark[1])


def test_a_line_shown_without_a_click_before_the_line_that_waits_is_not_the_landing():
    story = Story()
    story.say('Earlier.')
    story.begin()
    say_in_step(story, 'Set the scene.', interactive=False)
    say_in_step(story, 'Then this waits.')
    story.say('Next.')
    assert story.rollback() == dict(line('Then this waits.'), before=line('Set the scene.'),
                                    after=line('Next.'))



class Engine:
    """Ren'Py's RollbackLog, as the shim sees it (renpy-8.2.3 rollback.py).

    begin(): a new entry only when forced, after an interaction or after a
    checkpointed entry; the log is pruned at rollback_length. Say, input,
    display_menu and call_screen checkpoint after their interaction.
    rollback(1): pop until a checkpointed entry is counted, pop greedily
    back to the previous checkpoint, then append the rollback's entry and
    the restarted statement's (begin(force=True)).
    """

    def __init__(self, legacy=False, rollback_length=128):
        self.legacy = legacy
        self.rollback_length = rollback_length
        self.log = NS(log=[], current=None)
        self.did_interaction = True
        self.context = NS(rollback=True, current=None)
        self.ns = load_shim_functions(
            '_vnf_count_entry_interaction', '_vnf_rollback_came_back', '_vnf_rollback_removed_keys',
            '_vnf_rollback_log_snapshot', '_vnf_story_entry_key',
            namespace=dict(_VNF_CONTROL_EXCEPTIONS=(ControlFlow,), _VNF_NATIVE_DICT_TYPE=dict,
                           _VNF_NATIVE_LIST_TYPE=list))
        self.ns['renpy'].game = NS(log=self.log, context=lambda: self.context)
        self.ns['renpy'].store = NS(main_menu=False)
        self.ns['_vnf_pause_is_timed'] = lambda record: bool(record.get('timed'))
        self.runtime = self.ns['_vnf_runtime']
        self.runtime.rollback_serial = 0

    def begin(self, statement, force=False):
        self.context.current = statement
        current = self.log.current
        if not (force or self.did_interaction or (current is not None and self.counted(current))):
            return  # The statement runs inside the entry before it.
        self.did_interaction = False
        while len(self.log.log) > self.rollback_length:
            self.log.log.pop(0)
        entry = Entry(self.legacy)
        entry.statement = statement
        self.log.log.append(entry)
        self.log.current = entry

    def counted(self, entry):
        return getattr(entry, 'checkpoint' if self.legacy else 'hard_checkpoint')

    def interact(self, timed=False):
        """An interaction starts through ui.interact: the shim counts it,
        unless it is a timed pause (one passes at once after a rollback)."""
        self.did_interaction = True
        self.ns['_vnf_count_entry_interaction'](self.context, dict(timed=True) if timed else None)

    def checkpoint(self):
        setattr(self.log.current, 'checkpoint' if self.legacy else 'hard_checkpoint', True)

    def answered(self):
        """The interaction waiting now is answered: it checkpoints its entry."""
        self.checkpoint()

    def say(self, statement):
        self.begin(statement)
        self.interact()

    def rollback(self):
        """The rollback, through the shim's log hook; the verdict a rewind gets."""
        snapshot = self.ns['_vnf_rollback_log_snapshot'](self.log)
        checkpoints = 1
        while self.log.log:
            entry = self.log.log.pop()
            if self.counted(entry):
                checkpoints -= 1
            if checkpoints <= 0:
                break
        while self.log.log and not self.counted(self.log.log[-1]):
            entry = self.log.log.pop()
        restored = entry.statement
        appended = Entry(self.legacy)
        appended.statement = restored
        self.log.log.append(appended)
        self.log.current = appended
        self.begin(restored, force=True)
        self.runtime.rollback_serial += 1
        self.runtime.rollback_observed_serial = self.runtime.rollback_serial
        self.runtime.rollback_log_snapshot = (self.runtime.rollback_serial, snapshot)
        return self.ns['_vnf_rollback_came_back']()


def warmed(legacy=False, lines=300):
    """A story that has said this many lines: past 128 the log is at its cap."""
    engine = Engine(legacy)
    for index in range(lines):
        engine.say(('script.rpy', 'say', index))
        engine.answered()
    return engine


@pytest.mark.parametrize('lines', [300, 20])
@pytest.mark.parametrize('legacy', [False, True])
def test_a_rewind_from_the_second_prompt_of_one_statement_moved(legacy, lines):
    # python:
    #     first = renpy.input("First name?")
    #     last = renpy.input("Last name?")
    engine = warmed(legacy, lines)
    engine.begin(('script.rpy', 'python', 'names'))
    engine.interact()
    engine.answered()
    engine.interact()  # Waiting at the second prompt.
    assert engine.rollback() is False


@pytest.mark.parametrize('passes', [2, 3, 5])
@pytest.mark.parametrize('legacy', [False, True])
def test_a_rewind_in_a_called_screen_hub_loop_moved(legacy, passes):
    # label hub:
    #     call screen town_map
    #     $ hour += 1
    #     jump hub
    engine = warmed(legacy)
    hub = ('script.rpy', 'call_screen', 'hub')
    engine.begin(hub)
    engine.interact()
    for _ in range(passes - 1):
        engine.answered()
        engine.begin(('script.rpy', 'python', 'hour'))
        engine.begin(('script.rpy', 'jump', 'hub'))
        engine.begin(hub)
        engine.interact()
    assert engine.rollback() is False


@pytest.mark.parametrize('legacy', [False, True])
def test_a_plain_rewind_and_one_inside_a_python_block_moved(legacy):
    engine = warmed(legacy)
    engine.say(('script.rpy', 'say', 'last'))
    assert engine.rollback() is False
    engine = warmed(legacy)
    engine.begin(('script.rpy', 'python', 'two_says'))
    engine.interact()
    engine.answered()
    engine.interact()  # Py line two.
    assert engine.rollback() is False


@pytest.mark.parametrize('lines', [300, 20])
@pytest.mark.parametrize('legacy', [False, True])
def test_a_page_shown_after_the_last_checkpoint_came_back(legacy, lines):
    # The defeat page: a statement checkpoints without an interaction, the
    # page follows; the rollback restarts there and runs straight back.
    engine = warmed(legacy, lines)
    engine.begin(('epilogue.rpy', 'python', 'checkpoint'))
    engine.checkpoint()
    engine.begin(('epilogue.rpy', 'call_screen', 'defeat'))
    engine.interact()
    assert engine.rollback() is True


def test_a_page_restored_from_a_loaded_save_claims_nothing():
    engine = warmed()
    engine.begin(('epilogue.rpy', 'python', 'checkpoint'))
    engine.checkpoint()
    engine.begin(('epilogue.rpy', 'call_screen', 'defeat'))
    # Loaded here, from another run's save: the load reset finds no noted
    # interaction for these entries.
    keys = [engine.ns['_vnf_story_entry_key'](entry) for entry in engine.log.log]
    counts = engine.runtime.story_interactions
    for key in keys:
        counts.pop(key, None)
    engine.runtime.story_loaded_unknown = [key for key in keys if not counts.get(key)]
    engine.interact()
    assert engine.rollback() is False


# A rewind or a load used to drop the rows of the entries it left; a save made
# before it (that holds those entries) then lost its own lines before a landing.

def test_a_save_made_before_a_rewind_keeps_its_rows_for_a_landing_after_its_load():
    story = Story()
    story.say('Earlier line.')
    story.begin()
    story.publish(dict(type='choice_request', id='menu', full_items=[
        dict(label='Should I tell him?', is_caption=True), dict(label='Tell him.', is_caption=False)]),
        request=True)
    story.say('Right after the choice.', who='A')
    saved = list(story.log.log)  # A save on the line after the choice.
    story.rollback()  # Back onto the menu: its entries leave the log.
    # Load the save: its log holds the menu's and the line's entries again.
    story.log.log[:] = saved
    story.log.current = saved[-1]
    story.say('Second after.')
    assert story.rollback() == dict(line('Right after the choice.', 'A'), before=line('Should I tell him?'),
                                    after=line('Second after.'))


@pytest.mark.parametrize('legacy', [False, True])
def test_a_row_after_a_checkpoint_and_a_timed_pause_came_back(legacy):
    # Echoes' opening: renpy.checkpoint() with no interaction, the row types
    # in a timed pause, then the line waits. After the rollback the timed
    # pause passes at once: the game is back at the same line.
    engine = warmed(legacy)
    engine.begin(('echoes.rpy', 'python', 'checkpoint'))
    engine.checkpoint()
    engine.begin(('echoes.rpy', 'pause', 'typing'))
    engine.interact(timed=True)
    engine.say(('echoes.rpy', 'say', 'boot'))
    assert engine.rollback() is True


def test_a_rewind_that_interrupts_a_timed_pause_moved():
    # The rewind came during a timed pause after a line: the game goes back
    # to that line, an earlier interaction, not to the pause.
    engine = warmed()
    engine.say(('script.rpy', 'say', 'line'))
    engine.answered()
    engine.begin(('script.rpy', 'pause', 'timed'))
    engine.interact(timed=True)
    assert engine.rollback() is False

def test_landing_reference_uses_the_adjacent_delivered_line_only():
    from vnflight.format import build_wait_data, format_wait_text
    notice = dict(type="game_resumed", reason="rollback", _seq=2,
                  landed_after={"who": "Guide", "what": "Again.", "before": {"what": "Earlier."}})
    line = dict(type="dialogue", character="Guide", text="Again.")
    for events in ([notice, dict(line, _seq=3)], [dict(line, _seq=1), notice]):
        text = format_wait_text(build_wait_data(events))["text"]
        assert text.count("Again.") == 1
        assert "rolled back" in text and "Earlier." in text
    # Another speaker (and two actual occurrences) must remain distinct.
    text = format_wait_text(build_wait_data([notice, dict(line, character="Other", _seq=3),
                                             dict(line, _seq=4)]))["text"]
    assert text.count("Again.") == 3


def test_a_rollback_landing_is_a_story_boundary_for_the_in_game_back_button():
    from vnflight.handlers import _story_tail_has_boundary, _mark_story_only_act_result_continues
    result = {"ok": True, "text": "Restored line.", "_data": {
        "story": [{"type": "narration", "text": "Restored line."}],
        "lifecycle": [{"type": "game_resumed", "reason": "rollback"}],
        "playback_status": {"pause_reason": "held_for_advance", "rewind_hold": 2}}}
    assert _story_tail_has_boundary(result)
    _mark_story_only_act_result_continues(result)
    from vnflight.handlers import _note_story_left_open
    result.update(transaction_state="settled")
    _note_story_left_open(result)
    assert not result.get("story_continues")


def test_unread_line_before_a_rollback_is_delivered_once_without_a_second_quote():
    from vnflight.format import build_wait_data, format_wait_text
    notice = dict(type="game_resumed", reason="rollback", _seq=2,
                  landed_after={"what": "Landing.", "before": {"what": "Earlier."},
                                "after": {"what": "Still unread."}})
    line = dict(type="narration", text="Still unread.", _seq=1)
    data = build_wait_data([line, notice])
    text = format_wait_text(data)["text"]
    assert text.count("Still unread.") == 1
    assert text.index("Still unread.") < text.index("Game rolled back")
    assert '> "Landing."' in text and "Earlier." in text
    assert "after" in notice["landed_after"]
    other = dict(line, type="dialogue", character="Elsewhere")
    assert format_wait_text(build_wait_data([other, notice]))["text"].count("Still unread.") == 2


def test_the_terminal_row_before_a_rewind_keeps_its_delivery_id_and_only_one_copy():
    from vnflight.format import build_wait_data, format_wait_text
    row = dict(type="screen_text", _seq=95, texts=["Link ready."],
               passive_overlay_snapshot=True, overlay_delivery_ids=[-950001])
    notice = dict(type="game_resumed", reason="rollback", _seq=100,
                  landed_after={"what": "Listening.", "after": {"what": "Link ready."}})
    data = build_wait_data([row, notice])
    text = format_wait_text(data)["text"]
    assert text.count("Link ready.") == 1
    assert text.index("Link ready.") < text.index("Game rolled back")
    assert data["story"][0]["overlay_delivery_id"] == -950001
    # Ordinary modal text can be withheld, so it cannot replace a quote.
    modal = dict(type="screen_text", _seq=95, texts=["Link ready."])
    assert "Link ready." in build_wait_data([modal, notice])["story"][-1]["text"]


def test_following_quote_follows_the_actual_marked_landing_row():
    from vnflight.format import build_wait_data, format_wait_text
    data = build_wait_data([
        dict(type="game_resumed", reason="rollback", landed_after={
            "what": "Landing.", "after": {"what": "Later."}}),
        dict(type="narration", text="Landing.")])
    text = format_wait_text(data)["text"]
    assert text.count("Landing.") == 1 and text.index("> ") < text.index("Landing.") < text.index("Later."), text
    assert "story line below" not in text


def test_extended_landing_keeps_marker_when_recomposed():
    from vnflight.format import build_wait_data
    from vnflight.presentation import story_section, merge_sections, render_sections, _join_story_text
    data = build_wait_data([
        dict(type="game_resumed", reason="rollback", landed_after={
            "what": "One more.", "after": {"what": "Later."}}),
        dict(type="narration", text="One", story_id="a"),
        dict(type="narration", text="One more.", story_id="b", extends="a", append_text=" more.")])
    from vnflight.presentation import public_story_rows
    for row in public_story_rows(data["story"]):
        assert "rollback_following" not in row and "_rollback_following" not in row
    sections = [story_section(row) for row in data["story"]]
    text = render_sections(merge_sections([sections], join_story_text=_join_story_text))
    assert text.count("> One more.") == 1 and text.index("> One more.") < text.index("Later."), text


def test_unread_following_occurrence_is_delivered_once_before_marked_landing():
    from vnflight.format import build_wait_data, format_wait_text
    data = build_wait_data([
        dict(type="dialogue", character="B", text="Next."),
        dict(type="game_resumed", reason="rollback", landed_after={
            "who": "A", "what": "Here.", "before": {"what": "Before."},
            "after": {"who": "B", "what": "Next."}}),
        dict(type="dialogue", character="A", text="Here.", story_id="line")])
    text = format_wait_text(data)["text"]
    assert text.count("Next.") == 1
    assert text.index("Next.") < text.index("Game rolled back") < text.index("> [A] Here."), text


def test_following_marker_stays_private_and_survives_more_extensions():
    from vnflight.presentation import merge_story_rows, public_story_rows, story_section
    parts = [dict(type="narration", text="Go", _story_id="a", _rollback_following="Later.")]
    for i, word in enumerate((" on", " now")):
        parts.append(dict(type="narration", text=parts[-1]["text"] + word, _story_id="bc"[i],
                          _extends=parts[-1]["_story_id"], _append_text=word))
    row, = merge_story_rows(parts)
    assert story_section(row)["text"] == "> Go on now" + chr(10) + "  Later."
    assert public_story_rows([row]) == [dict(type="narration", text="Go on now")]
