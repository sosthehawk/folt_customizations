"""Which build this site is running: GET /api/method/folt_customizations.build_info.current.

The image records it at build time (erpnext-docker images/layered/Containerfile writes
build-info.json at the bench root: the CI build b<run>, the erpnext-docker commit, and every app's
commit). Promotion re-tags images rather than rebuilding them, so this is how the pipeline knows
staging and production are running the same build -- erpnext-docker's promote-production.yml waits
for staging to report a build before promoting it, and for production to report it afterwards.

Open to guests on purpose: the pipeline asks without a login. It returns build names and commit
hashes only (folt_customizations is a public repository), never configuration or secrets.
"""

import json
import os

import frappe

_FIELDS = ("build", "infra_revision", "built_at", "apps")


@frappe.whitelist(allow_guest=True, methods=["GET"])
def current():
	"""{build, infra_revision, built_at, apps: {app: commit}}; build is null outside a CI image."""
	path = os.path.join(frappe.utils.get_bench_path(), "build-info.json")
	try:
		with open(path) as f:
			info = json.load(f)
	except (OSError, ValueError):
		info = {}
	out = {k: info.get(k) for k in _FIELDS}
	apps = out["apps"] if isinstance(out["apps"], dict) else {}
	out["apps"] = {str(k): str(v) for k, v in apps.items()}
	# Never cached: a deploy changes the answer, and a stale "old build" would stall the pipeline.
	frappe.local.response["http_status_code"] = 200
	if getattr(frappe.local, "response_headers", None) is not None:
		frappe.local.response_headers["Cache-Control"] = "no-store"
	return out
