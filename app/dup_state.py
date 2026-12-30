"""Private durable journal. An unfinished row is a persistent mapping hold."""
from contextlib import closing, contextmanager
from collections import Counter
from contact_guard import digest
from datetime import datetime, timezone
import json
from io import BytesIO
from zipfile import ZipFile, ZIP_DEFLATED
from hashlib import sha256
from dup_local import atomic
from dup_write import MERGE_PREVIEW_VERSION, recovery_versions
from dup_cards import Invalid, display, parse, require
import re
import secrets
import sqlite3
import time


def preview_value(field):
    key, value, line, _ = field
    header = line[:-(len(value)+1)]
    if (re.search(r';\s*(?:encoding\s*=|value\s*=\s*"?binary|base64)', header, re.I)
            or 'data:' in line.casefold()):
        return f'{key} [hidden]'
    return display(key, value)


def preview_fields(source, other):
    labels = {}
    for field in source:
        key, _, _, group = field
        if group and key == 'X-ABLABEL':
            labels[group.casefold()] = preview_value(field)
    for field in (source-other).elements():
        key, value, line, group = field
        shown = preview_value(field)
        if shown != value:
            yield shown
            continue
        if key in ('TEL', 'EMAIL'):
            header = line[:-(len(value)+1)]
            if ';' in header:
                key += header[header.index(';'):]
            if group and (label := labels.get(group.casefold())):
                shown += f' ({label})'
        yield f'{key}: {shown}'


class Journal:
    @contextmanager
    def db(self):
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        with closing(sqlite3.connect(self.root/'journal.sqlite')) as db, db:
            db.row_factory = sqlite3.Row
            db.execute('CREATE TABLE IF NOT EXISTS protected(key TEXT PRIMARY KEY)')
            db.execute('''CREATE TABLE IF NOT EXISTS jobs(
                token TEXT PRIMARY KEY, pair TEXT, collection TEXT, kind TEXT, created REAL,
                status TEXT, pinned INTEGER, payload TEXT, progress TEXT, checksum TEXT)''')
            yield db

    def job(self, token):
        with self.db() as db:
            row = db.execute('SELECT * FROM jobs WHERE token=?',(token,)).fetchone()
            require(row, 'Unknown or expired operation.')
            return dict(row)

    def progress(self):
        with self.db() as db:
            rows = db.execute("SELECT progress,payload,kind,status FROM jobs WHERE status IN ('running','failed')")
            results = []
            for progress, payload, kind, status in rows:
                verified = json.loads(progress)
                cards = json.loads(payload)['before']
                results.append(dict(done=sum(c['id'] in verified for c in cards),
                                    total=len(cards), kind=kind, status=status))
            return results

    def holds(self):
        with self.db() as db:
            return [dict(pair=p,collection=c) for row in db.execute(
                "SELECT payload FROM jobs WHERE status NOT IN ('preview','complete','recovering','recovered')")
                    for p,c in json.loads(row[0])['targets']]

    def blocked(self,pair,collection=None):
        return any((pair is None or pair == h['pair']) and
                   (collection is None or collection == h['collection']) for h in self.holds())

    def settings(self,action,data):
        with self.db() as db:
            if action=='pin':
                require(type(data['pinned']) is bool)
                require(db.execute("UPDATE jobs SET pinned=? WHERE token=? AND status!='preview'",
                                   (data['pinned'],data['token'])).rowcount==1,'Unknown backup.')
            else:
                days = data['days']
                require(type(days) is int and 1<=days<=3650,'Invalid retention period.')
                db.execute(f'PRAGMA user_version={days}')
        return dict(message='Backup settings saved.')

    def prune(self):
        expired = []
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            days = db.execute('PRAGMA user_version').fetchone()[0] or 90
            expired = [r[0] for r in db.execute(
                "SELECT token FROM jobs WHERE status IN ('complete','recovered') AND pinned=0 AND created<?",
                (time.time()-days*86400,))]
            db.executemany('DELETE FROM jobs WHERE token=?',[(t,) for t in expired])
            db.execute("DELETE FROM jobs WHERE status='preview' AND created<?",(time.time()-900,))
        for token in expired:
            (self.root/(token+'.zip')).unlink(missing_ok=True)
        return days

    def history(self):
        days = self.prune()
        items = []
        with self.db() as db:
            protected = {r[0] for r in db.execute('SELECT key FROM protected')}
            for row in db.execute("SELECT * FROM jobs WHERE status!='preview' ORDER BY created DESC"):
                payload = json.loads(row['payload'])
                scope = row['pair'], row['collection']
                eligible = row['status']=='complete' and row['kind']=='apply'
                recovery = False
                hint = None
                if row['status'] in ('running','failed') and row['kind']=='apply':
                    progress = json.loads(row['progress'])
                    pending = progress.get('pending')
                    if payload['after'].get(pending):
                        keeper = next(c for c in payload['before'] if c['id']==pending)
                        target = ('the exact merged card (after); protected cards will not be overwritten'
                                  if keeper['protected'] else 'the exact original (before.raw) or merged card (after)')
                        hint = (f"Check {keeper['book']} keeper {pending} in the backup’s manifest.json. "
                                f"Preserve any other edits separately. Before confirming Resume, manually verify "
                                f"or correct this card to match {target}. Corrections require a new strong ETag.")
                    affected = recovery_versions(payload, progress) if row['status']=='failed' else {}
                    recovery = bool(affected) and all(not c['protected'] and
                        digest(scope,c['book'],c['uid']) not in protected
                        for c in payload['before'] if c['id'] in affected)
                cards = [dict(id=c['id'],label=c['book']+': '+c['label'],group=payload['group'],
                              restorable=eligible and not c['protected'] and
                              digest(scope,c['book'],c['uid']) not in protected)
                         for c in payload['before']]
                items.append(dict(token=row['token'],status=row['status'],pinned=bool(row['pinned']),
                                  created=datetime.fromtimestamp(row['created'],timezone.utc).isoformat(),
                                  can_resume=row['status'] in ('running','failed'),resume_hint=hint,cards=cards,
                                  can_restore=recovery or any(c['restorable'] for c in cards),
                                  can_restore_all=recovery or all(c['restorable'] for c in cards)))
        return dict(days=days,items=items)

    def preview(self,scope,kind,payload):
        if kind == 'apply':
            payload = dict(payload, preview_version=MERGE_PREVIEW_VERSION)
        token = secrets.token_hex(24)
        with self.db() as db:
            db.execute("DELETE FROM jobs WHERE status='preview' AND created<?",(time.time()-900,))
            db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,'preview',0,?,'{}',NULL)",
                       (token,*scope,kind,time.time(),json.dumps(payload)))
        changes = []
        for c in payload['before']:
            after = payload['after'][c['id']]
            verb = 'Delete' if after is None else 'Merge' if kind=='apply' else 'Restore'
            before = Counter(parse(c['raw'])) if c['raw'] else Counter()
            target = Counter(parse(after)) if after else Counter()
            original = before or target
            label = next((preview_value(f) for f in original if f[0] == 'FN'), c['label'])
            uid = next((preview_value(f) for f in original if f[0] == 'UID'), c['uid'])
            detail = f"{verb} {c['book']}: {label} (UID {uid})"
            if after:
                changesets = []
                for action, source, other in [('add', target, before), ('remove', before, target)]:
                    values = ', '.join(preview_fields(source, other))
                    if values:
                        changesets.append(f'{action}: {values}')
                detail += ': ' + ('; '.join(changesets) or 'verify keeper')
            changes.append(detail)
        previous = payload['local'].get('links', [])
        desired = payload.get('links_after', previous)
        for verb, source, target in [('Link',desired,previous), ('Unlink',previous,desired)]:
            for link in source:
                if link not in target:
                    changes.append(f"{verb} iCloud UID {link['icloud']['uid']} ↔ Google UID {link['google']['uid']}")
        if kind=='restore':
            if 'recovery' in payload:
                changes.append('Recover the interrupted merge. Only affected contacts will be restored.')
            changes.append('Restored UIDs will be quarantined from automatic sync for review.')
        return dict(token=token,summary=f"{len(payload['before'])} contacts; preview valid for 15 minutes.",changes=changes)
    def archive(self,job,payload):
        buf = BytesIO()
        with ZipFile(buf,'w',ZIP_DEFLATED) as z:
            z.writestr('manifest.json',job['payload'])
            for k,v in payload['local'].items():
                z.writestr(k+'.json',json.dumps(v))
            for c in payload['before']:
                if c['raw']:
                    z.writestr(c['book']+'/'+c['id']+'.vcf',c['raw'])
        blob = buf.getvalue()
        # Allow for the ZIP, rollback journal, progress rows and guard writes.
        import shutil
        reserve = 8 * 1024 * 1024 + 2 * len(job['payload'].encode())
        require(shutil.disk_usage(self.root).free >= len(blob) + reserve,
                'Not enough free space for backup and recovery. No contacts changed.')
        token = job['token']
        path = self.root/(token+'.zip')
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            # Transfer the hold in the same transaction as the verified backup.
            if 'recovery' in payload:
                source = db.execute("""SELECT progress FROM jobs WHERE token=? AND pair=? AND collection=?
                    AND kind='apply' AND status='failed'""",
                    (payload['recovery'],job['pair'],job['collection'])).fetchone()
                require(source and digest(source[0])==payload['recovery_progress'], 'Recovery preview expired.')
                db.execute("UPDATE jobs SET status='recovering' WHERE token=?", (payload['recovery'],))
            require(not db.execute("SELECT 1 FROM jobs WHERE pair=? AND collection=? AND status NOT IN ('preview','complete','recovering','recovered')",
                                   (job['pair'],job['collection'])).fetchone(),'Resume the unfinished operation first.')
            require(db.execute("UPDATE jobs SET status='running',checksum=? WHERE token=? AND status='preview'",
                               (sha256(blob).hexdigest(),token)).rowcount==1,'Preview already used.')
            atomic(path,blob)
            with ZipFile(path) as z:
                require(path.read_bytes()==blob and z.testzip() is None,'Backup verification failed.')

    def download(self,token):
        try:
            job = self.job(token)
            path = self.root/(job['token']+'.zip')
            require(job['checksum'] and sha256(path.read_bytes()).hexdigest()==job['checksum'])
            with ZipFile(path) as z:
                require(z.read('manifest.json').decode()==job['payload'])
            return path
        except Exception:
            raise Invalid('Backup not found or verification failed.') from None

    def record(self,token,progress,status='running'):
        with self.db() as db:
            require(db.execute("UPDATE jobs SET progress=?,status=? WHERE token=? AND status IN ('running','failed')",
                               (json.dumps(progress),status,token)).rowcount==1,'Invalid operation state.')
            if status=='complete':
                payload = json.loads(db.execute('SELECT payload FROM jobs WHERE token=?',(token,)).fetchone()[0])
                if 'recovery' in payload:
                    require(db.execute("UPDATE jobs SET status='recovered' WHERE token=? AND status='recovering'",
                                       (payload['recovery'],)).rowcount==1, 'Invalid recovery state.')
