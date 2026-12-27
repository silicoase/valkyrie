def text_of_parts($type):
  [.[] | select(.type == $type) | .text | strings] | join("\n");

def call_id:
  .callID // .id // "";

def tool_calls:
  map({
    tool_call_id: call_id,
    function_name: (.tool // ""),
    arguments: (if (.state.input | type) == "object" then .state.input else {} end)
  });

def observations:
  map({
    source_call_id: call_id,
    content: ((.state.output // .state.error // "") | if type == "string" then . else tojson end)
  });

def step:
  (.parts // []) as $parts |
  ($parts | text_of_parts("text")) as $message |
  if .info.role == "user" then
    {source: "user", message: $message}
  elif .info.role == "assistant" then
    ($parts | text_of_parts("reasoning")) as $reasoning |
    ($parts | map(select(.type == "tool"))) as $tools |
    select($message != "" or $reasoning != "" or ($tools | length) > 0) |
    {source: "agent", message: $message}
    + (if $reasoning != "" then {reasoning_content: $reasoning} else {} end)
    + (if ($tools | length) > 0 then
        {tool_calls: ($tools | tool_calls), observation: {results: ($tools | observations)}}
      else {} end)
  else empty end;

[.messages[]? | step] as $steps |
select(($steps | length) > 0) |
{
  schema_version: "ATIF-v1.7",
  session_id: (.info.id // $session_id),
  agent: {name: "opencode", version: (.info.version // "unknown")},
  steps: ($steps | to_entries | map(.value + {step_id: (.key + 1)}))
}
