"""Rendered labels are data, including literal Ren'Py metacharacters."""
from test_shim_static import load_shim_functions
from pathlib import Path
import subprocess
import pytest
from python_runtime_helpers import python_script_command, sdk_directory, sdk_python


def test_markup_conversion_stays_at_named_raw_text_intakes():
    """A new converter caller needs an explicit raw-text ownership decision."""
    import re
    allowed = {'visit', '_vnf_hidden_menu_indices', '_vnf_button_label', '_vnf_walk_screen',
               '_vnf_highlight_button', '_vnf_highlight_choice', '_walk', '_vnf_clean_event_text',
               '_vnf_character_callback', '_vnf_nvl_row_display_name', '_vnf_alt_speaker_name', '_vnf_character_display_name_state', '_vnf_nvl_entry_event', '_vnf_observe_visual',
               '_clean_label', '_vnf_input_wrapper', '_vnf_extract_widget_label', '_vnf_player_visible_text',
               '_vnf_layer_caption_text', '_vnf_author_text_string', '_vnf_holds_text_input', '_vnf_author_text'}  # Rendered Text.text still holds markup, but has already been substituted.
    # A menu row's label is raw intake, also when read through the engine's tag filter.
    allowed.add('_vnf_menu_label_forms')
    # The raw say text's own tokens, up to its last {fast}, not a published line.
    allowed.add('_vnf_fast_continuation_parent')
    # Native Text.text likewise retains markup after the engine substitutes it.
    # An unverified fallback instead strips tags from the original raw prompt;
    # neither intake evaluates interpolation again.
    allowed.update({'_vnf_native_prompt_text', '_vnf_input_after_draw'})
    # Character attributes are raw markup, read before the engine decorates a
    # line. Qualify the nested hook so unrelated functions named before cannot
    # acquire permission to convert already-rendered text.
    allowed_scopes = {('_vnf_wrap_character_text', 'before')}
    stack = []
    for line in (Path(__file__).resolve().parents[1]/'vnflight.rpy').read_text(encoding='utf-8').splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        indent = len(line) - len(line.lstrip())
        while stack and stack[-1][0] >= indent:
            stack.pop()
        definition = re.match(r'\s*def (\w+)\(', line)
        if definition:
            stack.append((indent, definition.group(1)))
        elif re.search(r'\b_vnf_(plain_text|substitute)\(', line):
            scope = tuple(name for _, name in stack)
            assert stack and (stack[-1][1] in allowed or scope in allowed_scopes), line


def test_raw_choice_bracket_escape_is_converted_once():
    ns = load_shim_functions('_clean_label')
    ns.update(_vnf_stringify=str, _vnf_substitute=lambda value: value.replace('[[', '['),
              _vnf_plain_text=lambda value, **kwargs: value)
    assert ns['_clean_label']('[[[[x]') == '[[x]'


@pytest.mark.parametrize('version', ['6.99.4', '7.5.2', '8.5.2'])
def test_sdk_tokenizer_preserves_distinct_display_labels(version, tmp_path):
    root = Path(__file__).resolve().parents[1]
    sdk, python = sdk_directory(version), sdk_python(version)
    command = python_script_command(python, root/'tools/probe_display_labels.py', sdk, root/'vnflight.rpy')
    result = subprocess.run(command, cwd=tmp_path, text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'Native tokenizer and display-label comparisons passed' in result.stdout


def test_anomaly_logs_bound_legacy_and_oversized_unicode_records(tmp_path):
    import os
    import threading
    from types import SimpleNamespace as NS
    ns = load_shim_functions('_vnf_append_diagnostic_log', '_vnf_append_anomaly_log', namespace=dict(
        _vnf_text=str, _vnf_os_module=os, _vnf_anomaly_log_lock=threading.RLock(),
        renpy=NS(config=NS(basedir=str(tmp_path)))))
    log = tmp_path/'vnflight_anomalies.log'
    log.write_bytes(b'legacy\n' * (1024 * 512))
    append = ns['_vnf_append_anomaly_log']
    assert append('latest failure\n')
    assert append('\u6771\u4eac' * (1024 * 512))
    assert append('next failure\n')
    assert all(path.stat().st_size <= 1024 * 1024 for path in tmp_path.glob('*.log*'))
    assert 'next failure' in log.read_text(encoding='utf-8')


def test_display_labels_remain_distinct_through_disabled_matching():
    ns = load_shim_functions('_vnf_normalize_focus_label',
        '_vnf_disabled_choice_is_rendered')
    normalize = ns['_vnf_normalize_focus_label']
    for label in ('Pick {A}', 'Pick {B}', 'Press { to open', 'Use [[array]]'):
        assert normalize(label) == label
        assert normalize(normalize(label)) == label
    choices = [dict(label='Pick {A}', index=1, disabled=True)]
    assert not ns['_vnf_disabled_choice_is_rendered'](choices[0], [dict(label='Pick {B}')])


def test_highlight_uses_the_enabled_choice_numbering_for_widget_and_label():
    import ast
    from types import SimpleNamespace as NS
    from test_modal_reachability import engine
    from test_shim_static import function_node, parse_shim_python
    from test_visible_action_scrape import Button, Return
    e = engine()
    ns = e.ns
    ns['vnf_player'].auto_skip_single_choice = False
    node = function_node(parse_shim_python(), '_vnf_highlight_choice')
    exec(compile(ast.Module(body=[node], type_ignores=[]), '<highlight>', 'exec'), ns)
    highlighted = []
    ns['_vnf_apply_visual_highlight'] = lambda f, label, owner: highlighted.append((f, label)) or True
    def native(items):
        root = e.add('custom', label='One')
        root.child.action = Return('one')
        other = Button('Two', Return('two'))
        root.children.append(other)
        focus = [NS(screen=root, x=50, y=50+i*80, w=200, h=50, widget=widget)
                 for i, widget in enumerate((root.child, other))]
        ns['renpy'].display.focus.focus_list[:] = focus
        menu = ns['_vnf_current_menu_context'][0]
        menu['frame']['called_screen'] = dict(screen='custom', layer=None)
        assert ns['_vnf_highlight_choice'](2)
        assert highlighted == [(focus[1], 'Two')]
        return 'two'
    ns['_vnf_make_menu_wrapper'](native, public_name='menu')([
        ('Caption', None), ('One', 'one'), ('Two', 'two')])
