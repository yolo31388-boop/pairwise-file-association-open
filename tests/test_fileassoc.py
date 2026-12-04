import pytest
import desktop.fileassoc as mod

CASES = [
    ("fas_encoding_detect", (1,)),
    ("fas_register_assoc", (1,)),
    ("fas_single_instance", (1,)),
    ("fas_busy_readonly", (1,)),
    ("fas_skeleton_first", (1,)),
    ("fas_path_check", (1,)),
    ("load_fileassoc", (1,)),
    ("build_fileassoc", (1,)),
    ("render_fileassoc", (1,)),
    ("validate_fileassoc", (1,)),
    ("metrics_fileassoc", (1,)),
    ("audit_fileassoc", (1,)),
    ("fallback_fileassoc", (1,)),
    ("determinism_fileassoc", (1,)),
    ("replay_fileassoc", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
