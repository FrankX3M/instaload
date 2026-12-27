"""Profile selection does not send messages or consume AI quota."""

import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import configure


class ProfileSelection(unittest.TestCase):
    def select(self, answers, current=""):
        calls = []

        def local(op, **params):
            calls.append(op)
            if op == "list":
                return {"bot": "test", "chats": [{"id": -100111}, {"id": -100222}]}
            self.assertEqual(op, "inspect")
            chat = params["chat"]
            return {
                "chat": chat,
                "title": {-100111: "First", -100222: "Second"}[chat],
                "username": "test",
                "kind": "group",
                "limit": 30,
                "used": 0,
            }

        out = io.StringIO()
        with (
            patch.object(configure, "call", side_effect=local),
            patch("builtins.input", side_effect=answers),
            redirect_stdout(out),
        ):
            target = configure.choose({"TELEGRAM_CHAT_ID": current})
        self.assertIn("First (-100111)", out.getvalue())
        self.assertIn("Second (-100222)", out.getvalue())
        self.assertEqual(calls, ["list", "inspect", "inspect", "inspect"])
        return target["chat"]

    def test_number(self):
        self.assertEqual(self.select(["2"]), -100222)

    def test_missing_minus(self):
        self.assertEqual(self.select(["100222"]), -100222)

    def test_invalid_is_not_saved_as_default(self):
        self.assertEqual(self.select(["12345", ""], "-100111"), -100111)

    def test_explicit_id(self):
        self.assertEqual(self.select(["-100111"]), -100111)
