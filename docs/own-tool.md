# A tool of your own

If your team already has a read-only tool that answers who is working on what, the hub can name
it in an `[also_ask]` table (see [deploy/hub.toml.example](../deploy/hub.toml.example)): `name`,
its MCP `server` and 1 to 4 read-only `tools`, and optionally its `install_url`. When new work
starts, `onthat_check` then has each agent ask those tools too, if the person connected them,
and call no other tool there; the Setup page links the install page, under Optional. Laptops get only the names:
Onthat never calls the tool and no credential for it passes through Onthat.
