"""EScreen backup transactions. Only the early boot hook can apply a queued restore."""

import errno
import os
import shutil
from datetime import datetime
import schedule

from catalog import Catalog, GROUPS, parse
from storage import ID, Problem, Store, digest, locked, publish_new, read, require, stage, sync


def result_error(exc):
    if isinstance(exc, Problem):
        return exc.args[0]
    if isinstance(exc, BlockingIOError):
        return "BUSY"
    if isinstance(exc, FileNotFoundError):
        return "MISSING"
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return "NO_SPACE"
    return "UNKNOWN"


def summary(meta):
    return {k: meta[k] for k in ("id", "kind", "name", "created", "protected", "bytes", "firmware")}


def slot(meta, index):
    require(type(index) is int and 0 <= index < len(meta["items"]), "BAD_INPUT")
    return meta["items"][index]


def review_sources(raw):
    from pgs_pkg.sources import fingerprint

    entries = parse(raw)["sources"]
    require(isinstance(entries, list) and len(entries) <= 16, "INVALID_CONFIG")
    result = []
    for e in entries:
        if e["id"] == "official":
            continue
        grants = e.get("developer", {})
        apps, systems = e.get("apps", []), grants.get("system_apps", [])
        require(
            all(
                isinstance(a, str) and a.isascii() and a.isidentifier() and len(a) <= 100
                for a in (*apps, *systems)
            )
            and len(apps) <= 64
            and len(systems) <= 64,
            "INVALID_CONFIG",
        )
        result.append(
            dict(
                id=e["id"],
                fingerprint=fingerprint(e["public_key"]),
                enabled=e["enabled"],
                apps=apps,
                systems=systems,
                allow_new=grants.get("allow_new", False),
            )
        )
    return result


class Service:
    groups = GROUPS

    def __init__(self, root, cid):
        self.catalog = Catalog(root)
        self.store = Store(root / "userdata/pgs/backups", cid)

    def state(self):
        if not os.path.lexists(self.store.path / "restore"):
            return {}
        return self.store.load("restore")

    def pending(self):
        job = self.state()
        return job if job.get("status") in ("queued", "applying") else None

    def create(self, groups, name, kind="manual", **kwargs):
        items = self.catalog.selection(groups)
        if kind == "manual":
            require(
                all(
                    group in items or (group == "saves" and any(k.startswith("save:") for k in items))
                    for group in groups
                ),
                "EMPTY",
            )
        with self.catalog.guard(items):
            return self.store.create(
                kind, name, items, self.catalog.capture, self.catalog.firmware(), **kwargs
            )

    def preview(self, ident, index):
        meta = self.store.meta(ident)
        row = slot(meta, index)
        key = row["key"]
        raw = self.store.content(meta, index)
        current, version = self.catalog.capture(key)
        require(version and version == row["version"], "INCOMPATIBLE")
        if key == "sources":
            require(current is None or current == raw, "TRUST_EXISTS")
        state = dict(
            id=ident,
            index=index,
            key=key,
            current=digest(current),
            target=row["hash"],
            version=version,
            firmware=digest(self.catalog.optional(self.catalog.root / "etc/escreen-firmware.json")),
        )
        return dict(
            token=self.store.token("restore-plan", state),
            key=key,
            same=current == raw,
            replace=current is not None,
            trust=review_sources(raw) if key == "sources" else [],
        )

    def enqueue(self, req):
        require(not self.pending(), "BUSY")
        view = self.preview(req["id"], req["index"])
        require(req["token"] == view["token"], "CHANGED")
        require(req["confirm"] == view["key"], "BAD_INPUT")
        require(not view["same"], "SAME")
        job = dict(
            id=req["id"], index=req["index"], key=view["key"], token=view["token"], status="queued", undo=None
        )
        self.store.save("restore", job)
        return {"status": "queued"}

    def boot(self):
        job = self.pending()
        if not job:
            return
        try:
            self.apply(job)
            job.update(status="restored", error="")
        except Exception as exc:
            # Stop on ambiguity. Never keep replaying a failed write on every boot.
            job.update(status="failed", error=result_error(exc))
        self.store.save("restore", job)

    def apply(self, job):
        ident, index, key = job["id"], job["index"], job["key"]
        meta = self.store.meta(ident)
        require(slot(meta, index)["key"] == key, "CHANGED")
        data = self.store.content(meta, index)
        target = self.catalog.file(key)
        view = self.preview(ident, index)
        if job["status"] == "applying" and view["same"]:
            sync(target.parent)
            return  # lost power after rename but before the success record
        require(view["token"] == job["token"], "CHANGED")
        self.catalog.parent(target, create=True)
        with stage(target, data) as tmp, self.catalog.guard([key], tmp):
            require(self.preview(ident, index)["token"] == job["token"], "CHANGED")
            if view["replace"] and not job["undo"]:
                undo = self.store.create(
                    "undo", "恢复前的配置", [key], self.catalog.capture, self.catalog.firmware()
                )
                job["undo"] = undo["id"]
            if job["undo"]:
                prior = self.store.verify(job["undo"])
                current, _ = self.catalog.capture(key)
                require(prior["items"][0]["hash"] == digest(current), "CHANGED")
            job["status"] = "applying"
            self.store.save("restore", job)
            require(self.preview(ident, index)["token"] == job["token"], "CHANGED")
            if view["replace"]:
                tmp.replace(target)
            else:
                publish_new(tmp, target)
            sync(target.parent)
            require(read(target, private=True) == data, "UNKNOWN")

    def listing(self, before):
        require(isinstance(before, str) and (not before or ID.fullmatch(before)), "BAD_INPUT")
        rows = []
        ids = [v for v in self.store.ids() if not before or v < before]
        for ident in ids[:20]:
            try:
                rows.append(summary(self.store.meta(ident)))
            except (Problem, OSError):
                rows.append(dict(id=ident, kind="damaged"))
        job = self.state()
        groups, invalid = self.catalog.available()
        return dict(
            format=1,
            rows=rows,
            more=len(ids) > len(rows),
            restore={k: v for k, v in job.items() if k not in ("token", "index")},
            free=shutil.disk_usage(self.store.path).free,
            groups=groups,
            invalid=invalid,
            schedule=schedule.status(self.store),
        )

    def request(self, req):
        actions = {
            "configure": {"enabled", "days", "minute", "keep", "token"},
            "list": {"before"},
            "create": {"name", "groups"},
            "verify": {"id"},
            "protect": {"id", "value"},
            "delete": {"id", "confirm"},
            "preview": {"id", "index"},
            "queue": {"id", "index", "token", "confirm"},
            "cancel": {"id"},
        }
        require(isinstance(req, dict) and isinstance(req.get("op"), str), "BAD_INPUT")
        op = req["op"]
        require(op in actions and set(req) == actions[op] | {"op"}, "BAD_INPUT")
        if op == "configure":
            return schedule.configure(self.store, req)
        if op == "list":
            return self.listing(req["before"])
        if op == "create":
            return summary(self.create(req["groups"], req["name"]))
        ident = req["id"]
        if op == "verify":
            meta = self.store.verify(ident)
            return dict(id=ident, items=[dict(key=i["key"], size=i["size"]) for i in meta["items"]])
        if op == "preview":
            return self.preview(ident, req["index"])
        if op == "queue":
            return self.enqueue(req)
        if op == "cancel":
            job = self.pending()
            require(job and job["id"] == ident and job["status"] == "queued", "CHANGED")
            self.store.save("restore", {"status": "cancelled", "id": ident})
            return {"status": "cancelled"}
        if op == "protect":
            meta = self.store.meta(ident)
            require(type(req["value"]) is bool, "BAD_INPUT")
            meta["protected"] = req["value"]
            self.store.save("manifest", meta, self.store.folder(ident))
            return summary(meta)
        job = self.pending()
        require(req["confirm"] == ident, "BAD_INPUT")
        require(not job or ident not in (job["id"], job["undo"]), "PROTECTED")
        self.store.remove(ident)
        return {"status": "deleted"}


def run(root, cid, request=None, *, boot=False, tick=False):
    # Lock the pre-existing private parent, including first use/key creation.
    Catalog(root)
    with locked(root / "userdata/pgs/backups"):
        service = Service(root, cid)
        if tick:
            if schedule.policy(service.store)["enabled"] and schedule.ready_clock() and schedule.idle():
                return schedule.perform(service, datetime.now())
            return
        if boot:
            return service.boot()
        return service.request(request)
