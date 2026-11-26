"""{space=N} draws horizontal space; the agent's text keeps the words apart."""
import pytest

from engine_visible_text import engine
from test_shim_static import load_shim_functions


@pytest.mark.parametrize('version', ['7.5.2', '8.5.2'])
def test_space_tag_separates_words(version):
    ns = load_shim_functions('_vnf_plain_text', namespace=dict(renpy=engine(version)))
    assert ns['_vnf_plain_text']('Word{space=20}word', allow=[]) == 'Word word'
    assert ns['_vnf_plain_text']('Keep {{space=20} escaped', allow=[]) == 'Keep {space=20} escaped'  # only "{{" escapes
