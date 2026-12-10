Prompt files for app/llm.py (tech-design 7 and 7.1): one <name>.md per prompt, name [a-z0-9_]+.
The file's text is the system prompt; its SHA-256 is logged in llm_calls.prompt_sha256 on every
call. Untrusted text (notes, earlier turns, page text) never goes here: callers pass it in
delimited data blocks inside messages, and prompts hold no names, phone numbers or IDs.
