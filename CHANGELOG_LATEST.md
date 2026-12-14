# fleet-agent-mcp v0.3.1

Security patch release.

### Security

- **Containment check in `teleport_unpack` hardened.** The check was a string prefix (`str(resolved).startswith(str(target))`), which let a member resolving to a sibling directory such as `<target>-evil/` through. Now `_safe_member_path()` uses `Path.is_relative_to` and restores regular files only. Regression tests in `tests/test_teleport_containment.py`.

Upgrade recommended for anyone who unpacks archives from untrusted sources through this server.
