"""Exercise Zuul's actual load diagnostic with the scheduler's class policy."""
import ast
from pathlib import Path
import types
import unittest
from unittest.mock import Mock


class NoNodeError(Exception):
    pass


scope = {'NoNodeError': NoNodeError}
exec(Path(__file__).with_name('zkobject_load_14_3.py').read_text(), scope)
ZKObject = scope['ZKObject']
# Defaults from ZKObject; NodesetRequest inherits these in upstream 14.3.0.
ZKObject.log_error_missing = True
ZKObject.delete_on_error = False
class NodesetRequest(ZKObject):
    pass

# Use the policy in the real entrypoint without booting a scheduler.
entrypoint = Path(__file__).resolve().parents[3] / 'deploy/zuul/server/scheduler/run.py'
policy = next(n for n in ast.parse(entrypoint.read_text()).body
              if isinstance(n, ast.Assign) and any(
                  isinstance(t, ast.Attribute) and t.attr == 'log_error_missing'
                  for t in n.targets))
exec(compile(ast.Module(body=[policy], type_ignores=[]), str(entrypoint), 'exec'),
     {'NodesetRequest': NodesetRequest})


class Diagnostics(unittest.TestCase):
    def load(self, cls, failure):
        ctx = Mock()
        ctx.sessionIsInvalid.return_value = False
        cls._getIOReadStreamFactory = Mock(return_value=object())
        cls._retryableLoad = Mock()
        cls._retry = Mock(side_effect=failure)
        with self.assertRaises(type(failure)) as raised:
            cls._loadData(ctx, '/zuul/nodeset/requests/request-id')
        self.assertIs(raised.exception, failure)
        return ctx.log

    def test_missing_consumed_request_is_still_raised_without_error_log(self):
        self.load(NodesetRequest, NoNodeError()).error.assert_not_called()

    def test_other_request_failures_remain_errors(self):
        for failure in (TimeoutError(), PermissionError(), RuntimeError('session lost')):
            with self.subTest(failure=type(failure)):
                self.load(NodesetRequest, failure).error.assert_called_once()

    def test_other_object_missing_remains_an_error(self):
        self.load(ZKObject, NoNodeError()).error.assert_called_once()


if __name__ == '__main__':
    unittest.main()
