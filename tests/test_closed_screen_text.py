"""Text of a screen that opens and closes before the next decision is story."""
import json

import pytest
from scripted_game import AUTO, call, running_bridge, virtual_clock, virtual_game  # noqa: F401

LETTER = "Dear Ada, the key is under the third step."


def surface(g, tag, labels, text, *, panel=False):
    rows = [dict(id=tag + ":" + label, display_label=label, source="button", type="other", index=i,
                 screen=tag, action_names=["Return"]) for i, label in enumerate(labels, 1)]
    buttons = [dict(id=row["id"], screen=tag, label=row["display_label"], index=row["index"],
                    actions=["Return"]) for row in rows]
    screen = dict(overlay_active=True, active_overlays=[tag], overlay_screens=[tag], overlay_texts=[text],
                  overlay_texts_by_screen={tag: [text]}, modal_overlay_screens=[tag]) if panel else {}
    frame = dict(overlay_active=True, modal_overlay_screens=[tag]) if panel else {}
    g.ev("screen_content", interactions=rows, buttons=buttons, screens=[tag], texts=[text],
         modal_screens=[tag], **screen)
    g.ev("screen_text", texts=[text], screens=[tag])
    g.frame(rows, buttons, new=True, awaited_screens=[tag], modal_screens=[tag],
            modal_texts_by_screen={tag: [text]}, **frame)


def show_letter(g, tag):
    if tag == "letter":  # Its only button is taken automatically.
        surface(g, tag, ["Continue"], LETTER)
        g.after(1.0, lambda: g.ev("auto_skipped", label="Continue"))
        return
    # A timed card, or bare ui text, has no controls.
    g.ev("screen_content", interactions=[], buttons=[], screens=[tag], texts=[LETTER])
    g.ev("screen_text", texts=[LETTER], screens=[tag])
    owned = {} if tag == "_transient" else dict(awaited_screens=[tag], modal_texts_by_screen={tag: [LETTER]})
    g.frame([], [], new=True, status=dict(AUTO), **owned)


def close(g):
    g.ev("screen_content", interactions=[], buttons=[], screens=[], texts=[])
    g.frame([], [], new=True, status=dict(AUTO))


def read(g, tool, **args):
    result, text, _ = call(g.ctx, tool, args)
    if g.ctx.output_format == "text":
        return text
    return json.dumps({k: v for k, v in result.items() if k[0] != "_"}, default=str)


@pytest.mark.parametrize("fmt", ["text", "json"])
@pytest.mark.parametrize("tag", ["letter", "card", "_transient"])
@pytest.mark.parametrize("line_after", [False, True])
@pytest.mark.parametrize("via", ["wait", "act"])
def test_text_before_a_menu_is_told_once(virtual_game, fmt, tag, line_after, via):
    g = virtual_game("closed-%s-%s-%s-%s" % (tag.strip("_"), line_after, via, fmt))
    g.ctx.output_format = fmt

    def rest():
        close(g)
        if line_after:
            g.ev("narration", text="You fold it away.")
        g.menu("fork", ["Go left", "Go right"])

    def scene():
        g.ev("narration", text="A letter lies here.")
        show_letter(g, tag)
        g.after(2.0, rest)

    if via == "act":
        g.menu("start", ["Open it", "Leave it"])
        call(g.ctx, "state")

        def click(g, command):
            g.ack_choice(command, "Open it")
            close(g)
            scene()
        g.script["act"] = click
        shown = read(g, "act", target="1", timeout=20)
    else:
        scene()
        shown = read(g, "wait", timeout=20)
    shown += read(g, "wait", timeout=10) + read(g, "state")
    # A JSON act reply lists its story twice, so compare with ordinary narration.
    assert shown.count("third step") == shown.count("A letter lies here.") > 0, shown
    if fmt == "text":
        assert shown.count("third step") == 1, shown


@pytest.mark.parametrize("fmt", ["text", "json"])
@pytest.mark.parametrize("panel", [False, True])
def test_text_before_an_open_modal_is_told(virtual_game, fmt, panel):
    g = virtual_game("closed-modal-%s-%s" % (panel, fmt))
    g.ctx.output_format = fmt
    show_letter(g, "card")

    def shop():
        close(g)
        surface(g, "shop", ["Buy", "Leave"], "Rope 5 gold", panel=panel)
    g.after(1.5, shop)
    shown = read(g, "wait", timeout=20)
    assert "third step" in shown and "Rope 5 gold" in shown, shown


@pytest.mark.parametrize("fmt", ["text", "json"])
@pytest.mark.parametrize("panel", [False, True])
def test_every_automatically_turned_page_is_told(virtual_game, fmt, panel):
    g = virtual_game("closed-pages-%s-%s" % (panel, fmt))
    g.ctx.output_format = fmt

    def page(number, labels):
        surface(g, "letter", labels, "Page %d text." % number, panel=panel)
        if len(labels) == 1:
            def turn():
                g.ev("auto_skipped", label=labels[0])
                page(number + 1, ["Next"] if number < 2 else ["Burn it", "Keep it"])
            g.after(1.0, turn)
    page(1, ["Next"])
    shown = "".join(read(g, "wait", timeout=20) for _ in range(3))
    assert all("Page %d text." % n in shown for n in (1, 2, 3)), shown


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_an_answered_question_is_not_repeated(virtual_game, fmt):
    g = virtual_game("closed-answered-" + fmt)
    g.ctx.output_format = fmt
    surface(g, "confirm", ["Yes", "No"], "Sell your sword?")
    assert "Sell your sword?" in read(g, "wait", timeout=5)

    def click(g, command):
        g.ack_choice(command, "Yes")
        close(g)
        g.menu("fork", ["Go left", "Go right"])
    g.script["act"] = click
    after = read(g, "act", target="1", timeout=20)
    assert "Go left" in after and "Sell your sword?" not in after, after
