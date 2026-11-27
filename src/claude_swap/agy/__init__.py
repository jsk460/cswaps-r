"""Switching between several Antigravity CLI (`agy`) logins, the way `cswaps codex` does for Codex.

agy keeps ONE live login in the OS secret store (macOS Keychain generic item service "gemini" account "antigravity";
Windows Credential Manager Generic target "gemini:antigravity"). Stored copies live in the same store under
"cswaps-agy" names; only non-secret slot facts (id, order, label, identity digest) go to a JSON file.
"""
