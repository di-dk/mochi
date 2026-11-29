"""Offline tests: a tool call written as text (<tool_call>{...}) is turned back into a real call."""
import copy
import json

from agent.core import Agent, load_config, make_policy


def agent(tmp_path):
    cfg = copy.deepcopy(load_config())
    cfg["sandbox"]["workspace"] = str(tmp_path / "ws")
    policy = make_policy(cfg)
    policy.audit_path = tmp_path / "audit.jsonl"
    a = Agent.__new__(Agent)                                  # no model server needed for this
    a.policy, a.cfg = policy, cfg
    a.registry = type("R", (), {"tools": {"plan_movie": 1, "calculate": 1}})()
    return a


def test_text_call_becomes_a_real_call(tmp_path):
    a = agent(tmp_path)
    text = 'Sure.\n<tool_call>\n{"name": "plan_movie", "arguments": {"title": "T", "scenes": [{"shots": [{"action": "a"}]}]}}\n</tool_call>'
    content, calls = a._text_tool_calls(text)
    assert content == "Sure." and len(calls) == 1 and calls[0]["name"] == "plan_movie"
    assert json.loads(calls[0]["arguments"])["scenes"][0]["shots"][0]["action"] == "a"


def test_missing_closing_tag_and_two_calls_and_string_arguments(tmp_path):
    a = agent(tmp_path)
    text = ('<tool_call>{"name": "calculate", "arguments": "{\\"expression\\": \\"1+1\\"}"}</tool_call>'
            '<tool_call>{"name": "plan_movie", "parameters": {"title": "x"}}')
    content, calls = a._text_tool_calls(text)
    assert [c["name"] for c in calls] == ["calculate", "plan_movie"] and content == ""
    assert json.loads(calls[0]["arguments"]) == {"expression": "1+1"} and json.loads(calls[1]["arguments"]) == {"title": "x"}
    assert calls[0]["id"] != calls[1]["id"]


def test_unknown_tool_bad_json_and_plain_text_are_left_alone(tmp_path):
    a = agent(tmp_path)
    for text in ('<tool_call>{"name": "rm_everything", "arguments": {}}</tool_call>', "<tool_call>{not json", "no call here"):
        assert a._text_tool_calls(text) == (text, [])
