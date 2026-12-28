# Where this comes from

No code here was copied from LG. How the machines talk was worked out by others:

- [anszom/rethink](https://github.com/anszom/rethink) (GPL-2.0), by Andrzej Szombierski and contributors: the protocol, the layout
  and codes of both status records, and the recorded messages in `tests/frames.json`. `setup-tool/provision.mjs` is based on
  its `rethink-setup.ts` and on pull request 131.
- [tylerfeldstein/lg-laundry-local](https://github.com/tylerfeldstein/lg-laundry-local) (GPL-2.0): its notes on the order of requests and on
  asking for the status, and the idea of a server inside the integration.

Because of this, the project has the same license, GPL-2.0.
