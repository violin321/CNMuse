"""Extra source resources have their own transfers and content decisions.

No write to videos or download_tasks: the normal publisher must never mistake
an extra resource for an already selected main video.
"""
from datetime import datetime
import hashlib
import json
import re
import uuid

from app.cd2_client import CD2Client
from app.database import get_db, get_setting
from app.source_resources import _assert_idle, source_links
from app.source_review import check_record
from app.source_change_review import assert_source_transfer, source_review_context

ACTIVE = {'pending', 'success', 'uncertain'}
DECISIONS = {'duplicate', 'alternative', 'parts', 'collection', 'unrelated', 'deferred'}


def _video(conn, code):
    row = conn.execute('SELECT * FROM videos WHERE code=?', (code,)).fetchone()
    if not row:
        raise ValueError('影片不存在')
    return dict(row)


def _batch(conn, video_id):
    row = conn.execute("SELECT * FROM supplement_batches WHERE video_id=? ORDER BY state='review' DESC,id DESC LIMIT 1", (video_id,)).fetchone()
    return dict(row) if row else None


def _members(conn, batch_id):
    return [dict(r) for r in conn.execute('SELECT * FROM supplement_members WHERE batch_id=? ORDER BY id', (batch_id,))]


def _revision(batch, members):
    return hashlib.sha256(json.dumps([batch,members],sort_keys=True).encode()).hexdigest()


def protected_identity(conn, identity, *, except_member=None):
    for task in conn.execute("SELECT id,video_code,magnet,status FROM download_tasks WHERE status IN ('pending','queued','running','success','superseded')"):
        if CD2Client.magnet_identity(task['magnet']) == identity:
            return {'code': task['video_code'], 'kind':'original', 'id':task['id']}
    row = conn.execute("""SELECT m.id,v.code FROM supplement_members m JOIN supplement_batches b ON b.id=m.batch_id
        JOIN videos v ON v.id=b.video_id WHERE m.identity=? AND m.status IN ('pending','success','uncertain')
        AND (? IS NULL OR m.id!=?) LIMIT 1""", (identity,except_member,except_member)).fetchone()
    return {'code':row['code'], 'kind':'supplement', 'id':row['id']} if row else None


def assert_primary_change_safe(conn, video_id):
    """A pointer edit must not orphan unfinished supplement review or publication."""
    if conn.execute("SELECT 1 FROM supplement_batches WHERE video_id=? AND state='review' LIMIT 1", (video_id,)).fetchone():
        raise ValueError('该影片还有补充资源待审核，请完成补充资源处理后再修改主链接')
    if conn.execute("""SELECT 1 FROM supplement_publications p WHERE p.video_id=? AND (
        p.state IN ('queued','publishing','needs_review') OR
        (p.state='files_published' AND (p.kind!='replace' OR p.id=(
            SELECT latest.id FROM supplement_publications latest WHERE latest.video_id=p.video_id
            AND latest.kind='replace' AND latest.state IN ('files_published','library_confirmed')
            ORDER BY latest.created_at DESC,latest.id DESC LIMIT 1)))) LIMIT 1""", (video_id,)).fetchone():
        raise ValueError('该影片还有补充发布待完成或核查，请处理发布记录后再修改主链接')
    if conn.execute("""WITH completed_files AS (
        SELECT DISTINCT json_extract(selected.value,'$.member_id') member_id,
            json_extract(selected.value,'$.path') candidate_path
        FROM supplement_publications p,
            json_each(CASE WHEN json_valid(p.manifest) THEN p.manifest ELSE '{}' END,'$.selection') selected
        WHERE p.video_id=? AND p.state IN ('files_published','library_confirmed')
            AND selected.type='object' AND json_type(selected.value,'$.member_id')='integer'
            AND json_type(selected.value,'$.path')='text'
        ) SELECT 1 FROM supplement_batches b JOIN supplement_members m ON m.batch_id=b.id,
            json_each(CASE WHEN json_valid(m.selected_paths) THEN
                CASE WHEN json_type(m.selected_paths)='array' THEN m.selected_paths ELSE '[]' END
                ELSE '[]' END) selected
        LEFT JOIN completed_files done ON done.member_id=m.id AND done.candidate_path=selected.value
        WHERE b.video_id=? AND b.state='reviewed' AND m.decision IN ('alternative','parts')
            AND m.status IN ('success','uncertain') AND selected.type='text'
            AND TRIM(selected.value)!='' AND done.member_id IS NULL LIMIT 1""", (video_id, video_id)).fetchone():
        raise ValueError('该影片还有已审核但未正式发布的补充内容，请处理后再修改主链接')


def snapshot(code, *, inspect=False, batch_id=None):
    with get_db() as conn:
        video = _video(conn,code)
        if batch_id is None:
            batch = _batch(conn,video['id'])
        else:
            row = conn.execute('SELECT * FROM supplement_batches WHERE id=? AND video_id=?', (batch_id,video['id'])).fetchone()
            if not row:
                raise ValueError('补充批次不存在')
            batch = dict(row)
        members = _members(conn,batch['id']) if batch else []
        known = {r['identity'] for r in conn.execute('SELECT m.identity FROM supplement_members m JOIN supplement_batches b ON b.id=m.batch_id WHERE b.video_id=?', (video['id'],))}
        primary = CD2Client.magnet_identity(video['magnet'] or '')
        check = check_record(conn,code)
        current=set(check['current_identities']) if check else set()
        links = source_links(conn,code)
        source_review = source_review_context(video, check, links)
        available = [link for link in links if link['identity'] in current and link['identity']!=primary and link['identity'] not in known and not protected_identity(conn,link['identity'])]
    resources=[]
    for member in members:
        item={**member,'selected_paths':json.loads(member['selected_paths']),'candidates':[]}
        if inspect and member['status'] in {'success','uncertain'}:
            try:
                result=CD2Client().inspect_main_video_candidates(member['staging_folder'],preserve_physical=True)
                if result.get('success'):
                    item['candidates']=result.get('candidates') or []
                else:
                    item['landing_message']='尚未确认视频落盘，可稍后刷新'
            except Exception:
                item['landing_message']='暂时无法核查暂存目录'
        resources.append(item)
    return {'success':True,'code':code,'batch':batch,'resources':resources,'available_count':len(available),'rejected_count':sum(m['status']=='rejected' for m in members) if batch and batch['state']=='review' else 0,
            'revision':_revision(batch,members),'source_check':check,'source_review':source_review,'preserves_existing_video':True}


def preview_candidate(code, member_id, *, path, revision, batch_id=None):
    """Resolve one current member's physical candidate without changing review state."""
    if not isinstance(path, str) or path.startswith(('/', '\\')):
        raise ValueError('候选路径必须位于当前补充资源暂存目录内')
    candidate_path = CD2Client._normalize_candidate_path(path)
    current = snapshot(code, batch_id=batch_id)
    if current['revision'] != revision or not current['batch']:
        raise ValueError('补充资源状态已变化，请刷新候选后预览')
    member = next((item for item in current['resources'] if item['id'] == member_id), None)
    if not member:
        raise ValueError('当前补充资源不存在，请重新打开候选列表')
    if member['status'] not in {'success', 'uncertain'}:
        raise ValueError('尚未确认补充资源落盘，可稍后刷新候选')
    stage = str(member['staging_folder'] or '').rstrip('/')
    root = str(current['batch']['root'] or '').rstrip('/')
    if not root or not stage.startswith(root + '/'):
        raise ValueError('补充资源暂存目录不可用，请重新核查')
    try:
        CD2Client.validate_staging_template(stage, current['batch']['dest_folder'], require_code=False)
    except ValueError as exc:
        raise ValueError('补充资源暂存目录不可用，请重新核查') from exc
    client = CD2Client()
    try:
        landing = client.inspect_main_video_candidates(stage, preserve_physical=True)
    except Exception as exc:
        raise ValueError('暂时无法核查补充资源暂存目录，请稍后刷新候选') from exc
    if not landing.get('success') or not landing.get('candidates'):
        raise ValueError('尚未确认补充资源视频落盘，可稍后刷新候选')
    if candidate_path not in {item.get('path') for item in landing['candidates']}:
        raise ValueError('该文件已不在当前补充资源候选列表，请刷新后预览')
    if snapshot(code, batch_id=batch_id)['revision'] != revision:
        raise ValueError('补充资源状态已变化，请刷新候选后预览')
    return client.get_file_preview_url(stage + '/' + candidate_path)


def submit(code, *, retry_rejected=False, confirm_source_change=False, source_revision=None):
    client=CD2Client()
    if not client.staging_template:
        raise ValueError('补充资源需要配置独立暂存目录')
    for key in ('scheduler_enabled','mdcng_enabled','mdcng_auto_trigger'):
        if get_setting(key,'true').lower()!='true':
            raise ValueError('请启用定时调度与 MDC-NG 协同后再补充资源')
    now=datetime.now().isoformat()
    reservations=[]
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        _assert_idle(conn,code)
        video=_video(conn,code)
        primary=CD2Client.magnet_identity(video['magnet'] or '')
        check=check_record(conn,code)
        links=source_links(conn,code)
        context = assert_source_transfer(video, check, links, confirm_source_change=confirm_source_change, source_revision=source_revision)
        links=[link for link in links if link['identity']!=primary and link['identity'] in check['current_identities']]
        batch=_batch(conn,video['id'])
        if not batch or batch['state']!='review':
            known={r['identity'] for r in conn.execute('SELECT m.identity FROM supplement_members m JOIN supplement_batches b ON b.id=m.batch_id WHERE b.video_id=?',(video['id'],))}
            links=[link for link in links if link['identity'] not in known and not protected_identity(conn,link['identity'])]
            if not links:
                return {'success':True,'submitted_count':0,'failed_count':0,'uncertain_count':0,'resource_count':0,'message':'没有可新增的资源；未重复提交'}
        if batch and batch['state']=='review' and batch['base_identity']!=primary:
            raise ValueError('主磁链已变化，请先核查旧补充资源')
        if not batch or batch['state']!='review':
            target=client.format_dest_folder(client.default_dest,actor=video['actor_name'] or '',code=code,title=video['title'])
            root=client.format_dest_folder(client.staging_template,actor=video['actor_name'] or '',code=code,title=video['title'])+'--supplement-'+uuid.uuid4().hex
            CD2Client.validate_staging_template(root,target,require_code=False)
            ident=conn.execute('INSERT INTO supplement_batches(video_id,root,dest_folder,base_identity,created_at,updated_at) VALUES(?,?,?,?,?,?)',
                (video['id'],root,target,primary,now,now)).lastrowid
            batch=dict(conn.execute('SELECT * FROM supplement_batches WHERE id=?',(ident,)).fetchone())
        history={r['identity'] for r in conn.execute("SELECT m.identity FROM supplement_members m JOIN supplement_batches b ON b.id=m.batch_id WHERE b.video_id=? AND b.id!=?",(video['id'],batch['id']))}
        for link in links:
            if link['identity']==primary or link['identity'] in history or link['identity'] not in check['current_identities']:
                continue
            member=conn.execute('SELECT * FROM supplement_members WHERE batch_id=? AND link_id=?',(batch['id'],link['id'])).fetchone()
            if member and not (retry_rejected and member['status']=='rejected'):
                continue
            existing=protected_identity(conn,link['identity'],except_member=member['id'] if member else None)
            if existing:
                # Original accepted resources are never adopted into this batch.
                continue
            normalized=CD2Client.normalize_download_link(link['magnet'])
            stage=batch['root']+'/resource-'+hashlib.sha256(link['identity'].encode()).hexdigest()
            if member:
                member_id=member['id']
                conn.execute("UPDATE supplement_members SET status='pending',error='',updated_at=? WHERE id=?",(now,member_id))
            else:
                member_id=conn.execute('''INSERT INTO supplement_members
                    (batch_id,link_id,identity,magnet,staging_folder,created_at,updated_at) VALUES(?,?,?,?,?,?,?)''',
                    (batch['id'],link['id'],link['identity'],normalized,stage,now,now)).lastrowid
            reservations.append((member_id,normalized,stage))
        if reservations:
            from app.source_change_review import record_source_decision
            record_source_decision(conn, code, decision='supplement', source_revision=context['source_revision'])
    accepted=uncertain=rejected=0
    for member_id,magnet,stage in reservations:
        try:
            result=client.add_offline_task(magnet=magnet,actor=video['actor_name'] or '',code=code,title=video['title'],
                dest_folder=batch['dest_folder'],staging_override=stage,inject_nfo=False,_supplement_member_id=member_id)
        except Exception:
            result={'success':False}
        status='success' if result.get('success') and not result.get('already_present') else ('rejected' if result.get('submission_rejected') else 'uncertain')
        accepted+=status=='success';uncertain+=status=='uncertain';rejected+=status=='rejected'
        message='' if status=='success' else ('CD2 明确拒绝，可核查后重试' if status=='rejected' else '提交结果未确认，保留资源保护；请先刷新落盘状态，不自动重交')
        with get_db() as conn:
            conn.execute('UPDATE supplement_members SET status=?,error=?,external_task_id=?,updated_at=? WHERE id=?',
                (status,message,result.get('task_id'),datetime.now().isoformat(),member_id))
    return {'success':True,'submitted_count':accepted,'failed_count':rejected,'uncertain_count':uncertain,
            'resource_count':len(reservations),'review_required':True,
            'message':f'补充资源：CD2 已接受 {accepted} 条、结果待核查 {uncertain} 条、拒绝 {rejected} 条；原影片状态保留'}


def decide(code, member_id, *, revision, decision, selected_paths=None, note=''):
    if decision not in DECISIONS:
        raise ValueError('请选择补充资源的内容分类')
    paths=selected_paths or []
    if not isinstance(paths,list) or len(paths)>500 or any(not isinstance(p,str) for p in paths) or len(set(paths))!=len(paths):
        raise ValueError('候选路径无效')
    if any(not p or p.startswith(('/', '\\')) or '\\' in p or '\x00' in p or any(part in {'','..','.'} for part in p.split('/')) for p in paths):
        raise ValueError('候选路径必须位于当前暂存目录内')
    current=snapshot(code,inspect=True)
    if current['revision']!=revision or not current['batch'] or current['batch']['state']!='review':
        raise ValueError('补充资源状态已变化，请刷新后确认')
    member=next((item for item in current['resources'] if item['id']==member_id),None)
    if not member:
        raise ValueError('补充资源不存在')
    if decision!='deferred':
        if member['status'] not in {'success','uncertain'} or not member['candidates']:
            raise ValueError('尚未确认视频落盘，可稍后刷新或暂缓审核')
        allowed={item['path'] for item in member['candidates']}
        if not paths or not set(paths).issubset(allowed):
            raise ValueError('请选择当前暂存目录中的候选视频')
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        video=_video(conn,code);batch=_batch(conn,video['id'])
        members=_members(conn,batch['id']) if batch else []
        if _revision(batch,members)!=revision or batch['base_identity']!=CD2Client.magnet_identity(video['magnet'] or ''):
            raise ValueError('原资源或补充资源已变化，请重新核查')
        conn.execute('UPDATE supplement_members SET decision=?,selected_paths=?,note=?,updated_at=? WHERE id=?',
            (decision,json.dumps(paths),str(note).strip()[:500],datetime.now().isoformat(),member_id))
    return snapshot(code)


def finish(code, revision):
    with get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        video=_video(conn,code);batch=_batch(conn,video['id'])
        members=_members(conn,batch['id']) if batch else []
        if not batch or batch['state']!='review' or _revision(batch,members)!=revision:
            raise ValueError('补充资源状态已变化，请刷新')
        if not members or any(m['decision']=='pending' for m in members):
            raise ValueError('请逐条确认内容或明确暂缓；原文件会保留')
        if batch['base_identity']!=CD2Client.magnet_identity(video['magnet'] or ''):
            raise ValueError('原资源已变化，请先核查')
        conn.execute("UPDATE supplement_batches SET state='reviewed',updated_at=? WHERE id=?",(datetime.now().isoformat(),batch['id']))
        conn.execute('UPDATE source_page_checks SET new_link_count=0 WHERE video_id=?',(video['id'],))
    return snapshot(code)
