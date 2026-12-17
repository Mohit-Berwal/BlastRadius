# Replay: pallets/flask issue #5084

**Cannot import Markup from flask**

Unedited output of `blastradius replay pallets/flask 5084`, run on commit `345f1844`, just before the fix. The agent could not see the issue's fix or anything later.

## Agent's steps

```
search {"query":"Markup","repo":"pallets/flask"}
read_code {"repo":"pallets/flask","path":"src/flask/__init__.py"}
search {"query":"from flask import Markup","repo":"pallets/flask"}
get_pr {"repo":"pallets/flask","number":4996}
read_code {"repo":"pallets/flask","path":"src/flask/__init__.py","start_line":1,"end_line":200}
impact {"target":"flask.Markup","repo":"pallets/flask"}
search {"query":"markupsafe.Markup","repo":"pallets/flask"}
read_code {"repo":"pallets/flask","path":"src/flask/json/tag.py"}
search {"query":"AttributeError Markup __getattr__","repo":"pallets/flask"}
search {"query":"cannot import Markup from flask","repo":"pallets/flask"}
get_issue {"repo":"pallets/flask","number":4520}
search {"query":"AttributeError __getattr__ Markup","repo":"pallets/flask","kinds":["issue"]}
```

## Agent's report

### Summary
Importing `Markup` from Flask fails in Flask 2.3.0 due to a logic bug in `src/flask/__init__.py` where the `__getattr__` method incorrectly handles the `Markup` attribute. The code has two `if name == "escape"` blocks, with the second block importing and returning `Markup` but still checking for `escape`. This results in `AttributeError: Markup` for both `from flask import Markup` and `flask.Markup` usage.

### Root cause
The bug exists in `src/flask/__init__.py:79-88` where `__getattr__` contains:

```python
if name == "escape":
    import warnings
    from markupsafe import Markup  # Should be escape, not Markup

    warnings.warn(
        "'flask.Markup' is deprecated and will be removed in Flask 2.4. Import"
        " 'markupsafe.Markup' instead.",
        DeprecationWarning,
        stacklevel=2,
    )
    return Markup
```

This block should check `if name == "Markup"` instead of `if name == "escape"`. The correct implementation was intended by PR #4996 which deprecated markupsafe exports, but the logic error was introduced during implementation.

### Files to change
- `src/flask/__init__.py` - Fix the `__getattr__` logic to properly handle `Markup` import from markupsafe with correct condition check

### What else is affected
- Any code attempting to use Flask's Markup functionality must now import from `markupsafe` directly
- The `TagMarkup` class in `src/flask/json/tag.py` (line 187) uses `markupsafe.Markup` correctly, showing the intended import pattern
- Flask's deprecation warning system for Markup is non-functional due to this bug

### Tests to run
- Existing test `tests/test_helpers.py` - Verify import patterns work correctly after fix
- New test to verify `flask.Markup` now works and emits proper deprecation warning
- Integration test for JSON serialization using TagMarkup to ensure no regression

### Related history
- PR #4996 "deprecate markupsafe exports" (merged 2023-02-23) intended to add this functionality but contained the implementation bug
- No open issue found reporting this specific import failure

### Confidence
High - The bug is clearly visible in the source code with incorrect conditional logic. The intended behavior is documented in PR #4996 and working examples in related modules confirm the correct import pattern should be `from markupsafe import Markup`. The mismatch between the warning message (referencing flask.Markup) and the condition check (testing for escape) is definitive evidence of the bug.

**Unverified**: Whether this bug exists in Flask versions newer than 2.3.1.dev shown in the repository, or if it has been fixed in subsequent releases.

## The real fix (PR #5085)

```diff
diff --git a/src/flask/__init__.py b/src/flask/__init__.py
index 77ac68fb..9973dd48 100644
--- a/src/flask/__init__.py
+++ b/src/flask/__init__.py
@@ -76,7 +76,7 @@ def __getattr__(name):
         )
         return escape
 
-    if name == "escape":
+    if name == "Markup":
         import warnings
         from markupsafe import Markup
 
```
