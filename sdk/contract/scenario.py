import sys

import agent_trace_evals as ate

ate.configure(endpoint=sys.argv[1], key=sys.argv[2], service_name="contract")


@ate.trace_tool("lookup")
def lookup(x):
    return x * 2


@ate.trace_agent("auditor")
def agent(x):
    with ate.model_call("claude-sonnet-5-5", "anthropic") as call:
        call.record(input_tokens=10, output_tokens=3)
    return lookup(x)


agent(4)
ate.flush()
