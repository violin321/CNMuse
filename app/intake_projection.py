"""Shared, persisted intake state for workbench and catalog surfaces.

This projection is read-only: it never checks cloud files or changes workflow
state. Consumers apply their own scope and pagination to the returned CTE.
"""
from app.subscription_scope import subscription_expected_sql
from app.cd2_client import CD2Client

_WORKFLOW_JOB_TYPES = (
    'push_video', 'push_source_resources', 'push_source_supplements', 'publish_supplement',
    'resolve_collection_main_video', 'resolve_collection_parts', 'archive_detected_collection',
    'publish_assigned_collection_main', 'publish_assigned_collection_parts',
    'organize_video', 'verify_mdc_result', 'mdc_fallback', 'repair_mdc_code_only',
)
_WORKFLOW_JOBS_SQL = ','.join("'" + name + "'" for name in _WORKFLOW_JOB_TYPES)

# id, title, group, explanation, safe next action
STAGES = [
    ('metadata_conflict', '元数据冲突', 'attention', '元数据与影片身份存在冲突；即使 Emby 已收录，也不能视为处理完成。', '核对刮削结果，不要直接解除保护重推。'),
    ('review', '多视频待确认', 'attention', '检测到多个候选文件，需要确定主片、分集或合集归属。', '打开候选审核，可预览后再选择。'),
    ('source_review', '多链接资源待核查', 'attention', '本片的多链接资源批次尚未完成统一审核。', '打开来源资源核对每条链接及当前处理状态。'),
    ('source_change', '来源待核对', 'attention', '本地主资源与源页记录尚需核对，可能涉及手动换链、源页多链接或待确认状态。', '核对源页与本地主资源，可保留原资源完成核对，或确认后转存补充资源。'),
    ('publication_review', '补充发布待核查', 'attention', '补充文件发布中断或结果待核查；原片入库不表示补充发布已完成。', '打开正式发布记录，核对原计划后继续。'),
    ('supplement_review', '补充资源待审核', 'attention', '补充资源已有独立转存记录，内容审核尚未完成。', '打开补充资源，核对落盘文件并完成内容判断。'),
    ('supplement_publish', '补充内容待发布', 'attention', '已审核的同作版本或连续分段仍有文件尚未正式发布。', '打开正式发布，核对原资源和待发布文件。'),
    ('job_failed', '后台任务待核查', 'attention', '当前流程仍在等待的最近后台任务已失败。', '查看后台任务及错误；核对外部结果后再决定是否重试。'),
    ('transfer_uncertain', '转存结果待核查', 'attention', '本地已预留转存，但尚未确认远端提交结果；可能已经接收，不能直接重交。', '查看转存记录，核对远端任务与文件后再处理；防重复保护继续保留。'),
    ('shared', '共享资源待确认', 'attention', '多个片库记录使用相同磁链，文件归属尚需确认。', '检查共享资源，逐个分配候选文件。'),
    ('leftovers', '剩余候选待确认', 'attention', '主片处理后仍有候选文件尚未确认归属。', '打开共享资源审核，逐个核对剩余候选；已发布或已忽略的文件不会重复处理。'),
    ('folded', '已收录 · 仅剩候选', 'folded', '主片已由 Emby 对账收录，仅剩候选归属待确认。', '可按需展开审核。'),
    ('transfer_failed', '转存失败', 'attention', '本地记录的最近转存状态为失败，不代表已查明远端原因。', '先看提交记录和失败信息，再决定是否重试。'),
    ('mdc_failed', '刮削失败', 'attention', '整理或刮削未完成，请核对任务记录与目标文件。', '查看具体错误；确认原因后使用原有处理入口。'),
    ('manual_review', '待人工核查', 'attention', '当前状态需要人工核查，不能自动判定为已完成。', '核对原始状态和后台任务，不要批量重推。'),
    ('missing_magnet', '缺少磁链', 'waiting', '在当前订阅范围内，但还没有可提交的磁力链接。', '手动补充磁链，或等待源站后续更新。'),
    ('awaiting_transfer', '待提交', 'waiting', '尚未记录 CD2 接受成功。', '提交转存；重复保护和共享资源检查仍然有效。'),
    ('awaiting_file', '待落盘核验', 'processing', 'CD2 已接受，不等于离线下载完成；尚无合格主视频已落盘的确认。', '等待自动核验，或提交一次落盘检查。'),
    ('awaiting_mdc', '等待刮削结果', 'processing', '主视频已准备或发布，尚未核验 MDC-NG 的最终结果。', '等待结果对账，不要重复提交。'),
    ('awaiting_metadata', '待元数据核验', 'processing', 'MDC-NG 回调尚不足以证明元数据属于当前影片。', '等待身份核验；失败时转入待处理。'),
    ('publication_processing', '补充内容发布中', 'processing', '补充文件正式发布已排队或执行中。', '等待当前发布任务，不要重复提交。'),
    ('background_processing', '后台任务处理中', 'processing', '当前影片仍有转存、发布或核验任务排队或执行中。', '查看当前任务结果，不要重复提交。'),
    ('awaiting_supplement_emby', '补充内容待入库核验', 'processing', '补充文件已有发布记录，尚未由 Emby 对账确认。', '等待媒体库对账，或在系统设置中立即执行。'),
    ('awaiting_emby', '待 Emby 入库', 'processing', '刮削环节已有完成记录，尚未由媒体库对账确认入库。', '等待定时媒体库对账，或在系统设置中立即执行。'),
    ('archived', '已归档合集', 'done', '合集走独立归档流程，不作为普通单片自动刮削。', '可在影视片库中查看合集。'),
    ('complete', '已入库', 'done', '当前本地快照显示 Emby 已收录，且没有已知元数据冲突。', '无需重复转存。'),
]
META = {s[0]: dict(id=s[0], label=s[1], group=s[2], reason=s[3], next_step=s[4]) for s in STAGES}
_STAGE_ORDER = 'CASE stage ' + ' '.join(f"WHEN '{s}' THEN {i}" for i, s in enumerate(META)) + ' END'
_PUBLISH_DATE = "NULLIF(TRIM(publish_time),'')"
_PUBLISH_DATE_MISSING = f'CASE WHEN {_PUBLISH_DATE} IS NULL THEN 1 ELSE 0 END'
# Only these fixed SQL fragments can reach ORDER BY; user input is never interpolated.
SORT_ORDERS = {
    'priority': f'{_STAGE_ORDER}, {_PUBLISH_DATE_MISSING}, {_PUBLISH_DATE} DESC, id DESC',
    'publish_time_desc': f'{_PUBLISH_DATE_MISSING}, {_PUBLISH_DATE} DESC, id DESC',
    'publish_time_asc': f'{_PUBLISH_DATE_MISSING}, {_PUBLISH_DATE} ASC, id DESC',
    'created_at_desc': 'created_at DESC, id DESC',
    'code_asc': 'code COLLATE NOCASE ASC, code ASC, id DESC',
}

# Unlike the primary stage, reminders are independent: one film may need both
# a resource decision and a publication check. Only fixed predicates reach SQL.
REMINDERS = (
    ('resources', '资源待确认', '多视频、多链接与剩余候选', 'ph-stack',
     "stage!='folded' AND (mdc_status='collection_review' OR source_review_pending_count>0 OR leftover_candidate_count>0 OR shared_review_pending_count>0)"),
    ('supplement_review', '补充资源待审核', '核对补充文件的内容与归属', 'ph-files',
     'supplement_pending_count>0 OR supplement_stale_review_count>0'),
    ('supplement_publish', '待正式发布', '已审核内容尚未整合入库', 'ph-upload-simple',
     'supplement_publishable_count>0'),
    ('source_change', '来源待核对', '核对主资源与源页记录', 'ph-git-branch',
     'source_change_pending_count>0'),
    ('issues', '异常需处理', '失败、身份冲突或发布待核查', 'ph-warning-circle',
     "stage IN ('metadata_conflict','mdc_failed','manual_review','transfer_failed','job_failed','publication_review','transfer_uncertain') OR publication_review_count>0 OR failed_job_count>0 OR mdc_status='failed' OR (unconfirmed_transfer_count>0 AND active_transfer_job_count=0) OR (download_status='failed' AND in_emby=0)"),
)
REMINDER_FILTERS = {row[0]: '(' + row[4] + ')' for row in REMINDERS}

# Discovery only. Saving a decision always revalidates the exact candidate,
# physical source generation and target through shared_confirmation_snapshot.
GROUP_LINKS_SQL = """SELECT code, magnet_key(magnet) identity FROM videos
    UNION SELECT m.video_code,l.identity FROM video_resource_members m
        JOIN video_source_links l ON l.id=m.link_id JOIN download_tasks t ON t.id=m.task_id
        WHERE m.included=1 AND t.status='success' AND t.video_code=m.video_code
          AND magnet_key(t.magnet)=l.identity
    UNION SELECT r.video_code,magnet_key(r.old_magnet) FROM video_resource_replacements r
        WHERE EXISTS (SELECT 1 FROM retained_resource_candidates c WHERE c.resource_id=r.id
                      AND c.state IN ('pending_review','assigned_pending'))"""


def intake_snapshot_cte():
    # One aggregate per table, no correlated latest-task scan for each film.
    return f"""WITH task_rollup AS (
        SELECT video_code, MAX(id) latest_id, COUNT(*) attempt_count,
            SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) unconfirmed_transfer_count
        FROM download_tasks GROUP BY video_code
    ), magnet_keys AS MATERIALIZED (
        SELECT id, magnet_key(magnet) resource_key FROM videos
    ), shared AS (
        SELECT resource_key, COUNT(*) resource_count FROM magnet_keys
        WHERE resource_key != '' GROUP BY resource_key HAVING COUNT(*) > 1
    ), group_links AS MATERIALIZED ({GROUP_LINKS_SQL}), group_sources AS (
        SELECT DISTINCT code FROM group_links WHERE identity IN (
            SELECT identity FROM group_links WHERE identity!='' GROUP BY identity HAVING COUNT(*)>1)
    ), successful_tasks AS (
        SELECT video_code, MAX(id) latest_id FROM download_tasks
        WHERE status='success' GROUP BY video_code
    ), candidate_rollup AS (
        -- Only the current manifest with a reachable shared-review source.
        -- Replaced generations live in retained_resource_candidates instead.
        SELECT cc.video_id, cc.video_code, COUNT(*) pending_count,
            MAX(safe_staging(source_task.staging_folder, source_task.dest_folder)=0
                OR magnet_key(source_task.magnet)!=source_key.resource_key
                OR safe_candidate(cc.candidate_path)=0) invalid_source
        FROM collection_candidates cc
        JOIN successful_tasks st ON st.video_code=cc.video_code
        JOIN download_tasks source_task ON source_task.id=st.latest_id
        JOIN magnet_keys source_key ON source_key.id=cc.video_id
        WHERE cc.state IN ('pending_review','assigned_pending')
          AND TRIM(COALESCE(source_task.staging_folder,'')) != ''
          AND source_key.resource_key != ''
        GROUP BY cc.video_id, cc.video_code
    ), retained_task_rows AS (
        SELECT r.id resource_id,r.video_code,r.old_magnet,
            json_extract(task.value,'$.id') task_id,
            json_type(task.value,'$.id') task_id_type,
            json_extract(task.value,'$.video_code') snapshot_code,
            json_extract(task.value,'$.magnet') snapshot_magnet,
            json_extract(task.value,'$.staging_folder') snapshot_staging,
            json_extract(task.value,'$.dest_folder') snapshot_destination,
            ROW_NUMBER() OVER(PARTITION BY r.id ORDER BY json_extract(task.value,'$.id') DESC) task_order
        FROM video_resource_replacements r,
            json_each(CASE WHEN json_valid(r.old_snapshot) THEN
                CASE WHEN json_type(r.old_snapshot,'$.tasks')='array'
                    THEN json_extract(r.old_snapshot,'$.tasks') ELSE '[]' END ELSE '[]' END) task
        WHERE task.type='object' AND json_extract(task.value,'$.status')='success'
          AND CASE WHEN json_valid(r.old_snapshot) THEN
            json_type(r.old_snapshot,'$.video')='object'
            AND json_type(r.old_snapshot,'$.video.code')='text'
            AND json_type(r.old_snapshot,'$.video.title')='text'
            AND json_extract(r.old_snapshot,'$.video.code')=r.video_code ELSE 0 END
          AND NOT EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(r.old_snapshot) THEN
                CASE WHEN json_type(r.old_snapshot,'$.tasks')='array'
                    THEN json_extract(r.old_snapshot,'$.tasks') ELSE '[]' END ELSE '[]' END) invalid
            WHERE invalid.type='object' AND json_extract(invalid.value,'$.status')='success'
              AND (COALESCE(json_type(invalid.value,'$.id'),'')!='integer' OR json_extract(invalid.value,'$.id')<=0
                   OR json_extract(invalid.value,'$.id')>9223372036854775807))
    ), retained_candidate_rollup AS (
        SELECT source.video_code,COUNT(*) pending_count, MAX(safe_candidate(candidate.candidate_path)=0) invalid_source
        FROM retained_task_rows source JOIN download_tasks task ON task.id=source.task_id
        JOIN retained_resource_candidates candidate ON candidate.resource_id=source.resource_id
        WHERE source.task_order=1 AND source.task_id_type='integer' AND source.task_id>0
          AND source.snapshot_code=source.video_code
          AND magnet_key(source.old_magnet)!=''
          AND magnet_key(source.snapshot_magnet)=magnet_key(source.old_magnet)
          AND task.status='superseded'
          AND task.video_code=source.video_code AND task.staging_folder=source.snapshot_staging
          AND task.dest_folder=source.snapshot_destination
          AND TRIM(COALESCE(task.staging_folder,''))!=''
          AND safe_staging(task.staging_folder,task.dest_folder)=1
          AND magnet_key(task.magnet)=magnet_key(source.old_magnet)
          AND candidate.state IN ('pending_review','assigned_pending')
        GROUP BY source.video_code
    ), source_decision_rollup AS (
        SELECT video_id,generation,primary_identity,MAX(id) decision_id
        FROM source_change_decisions GROUP BY video_id,generation,primary_identity
    ), source_rollup AS (
        SELECT video_id, COUNT(*) source_resource_count
        FROM video_source_links GROUP BY video_id
    ), supplement_rollup AS (
        SELECT b.video_id, COUNT(*) supplement_resource_count,
            SUM(CASE WHEN b.state='review' AND current_key.resource_key!='' AND b.base_identity=current_key.resource_key
                THEN 1 ELSE 0 END) supplement_pending_count,
            MAX(CASE WHEN b.state='review' AND current_key.resource_key!='' AND b.base_identity=current_key.resource_key
                THEN b.id END) supplement_review_batch_id,
            SUM(CASE WHEN current_key.resource_key='' OR b.base_identity!=current_key.resource_key
                THEN 1 ELSE 0 END) supplement_stale_count,
            SUM(CASE WHEN b.state='review' AND (current_key.resource_key='' OR b.base_identity!=current_key.resource_key)
                THEN 1 ELSE 0 END) supplement_stale_review_count
        FROM supplement_batches b JOIN supplement_members m ON m.batch_id=b.id
        JOIN magnet_keys current_key ON current_key.id=b.video_id
        GROUP BY b.video_id
    ), completed_supplement_files AS (
        -- A reviewed file already handled by any completed publication must
        -- not reappear when a later replacement removes it from the primary.
        SELECT DISTINCT p.video_id,
            json_extract(selected.value,'$.member_id') member_id,
            json_extract(selected.value,'$.path') candidate_path
        FROM supplement_publications p,
            json_each(CASE WHEN json_valid(p.manifest) THEN p.manifest ELSE '{{}}' END,'$.selection') selected
        WHERE p.state IN ('files_published','library_confirmed')
          AND selected.type='object'
          AND json_type(selected.value,'$.member_id')='integer'
          AND json_type(selected.value,'$.path')='text'
    ), unpublished_supplement_files AS (
        SELECT DISTINCT b.video_id,b.id batch_id,m.id member_id,selected.value candidate_path
        FROM supplement_batches b JOIN supplement_members m ON m.batch_id=b.id
        JOIN magnet_keys current_key ON current_key.id=b.video_id,
            json_each(CASE WHEN json_valid(m.selected_paths) THEN
                CASE WHEN json_type(m.selected_paths)='array' THEN m.selected_paths ELSE '[]' END
                ELSE '[]' END) selected
        LEFT JOIN completed_supplement_files done ON done.video_id=b.video_id
            AND done.member_id=m.id AND done.candidate_path=selected.value
        WHERE b.state='reviewed' AND m.decision IN ('alternative','parts')
          AND b.base_identity=current_key.resource_key AND current_key.resource_key!=''
          AND m.status IN ('success','uncertain') AND selected.type='text'
          AND TRIM(selected.value)!='' AND done.member_id IS NULL
    ), unpublished_supplement_rollup AS (
        SELECT video_id,COUNT(*) supplement_publishable_count,
            MAX(batch_id) supplement_publish_batch_id
        FROM unpublished_supplement_files GROUP BY video_id
    ), completed_replacement_generation AS (
        SELECT id,ROW_NUMBER() OVER (
            PARTITION BY video_id ORDER BY created_at DESC,id DESC) generation_order
        FROM supplement_publications
        WHERE kind='replace' AND state IN ('files_published','library_confirmed')
    ), publication_rollup AS (
        SELECT p.video_id,
            SUM(CASE WHEN p.state='needs_review' OR
                (p.state IN ('queued','publishing') AND COALESCE(j.status,'') NOT IN ('queued','running'))
                THEN 1 ELSE 0 END) publication_review_count,
            SUM(CASE WHEN p.state IN ('queued','publishing') AND
                j.status IN ('queued','running') THEN 1 ELSE 0 END) publication_pending_count,
            SUM(CASE WHEN p.state='files_published' AND
                (p.kind!='replace' OR generation.generation_order=1)
                THEN 1 ELSE 0 END) publication_awaiting_emby_count
        FROM supplement_publications p LEFT JOIN background_jobs j ON j.id=p.job_id
        LEFT JOIN completed_replacement_generation generation ON generation.id=p.id
        GROUP BY p.video_id
    ), job_links AS (
        -- Cross-number candidate publication protects both source and target.
        SELECT DISTINCT j.id,j.job_type,j.status,j.created_at,relation.value video_code
        FROM background_jobs j,
            json_each(json_array(
                json_extract(CASE WHEN json_valid(j.payload) THEN j.payload ELSE '{{}}' END,'$.code'),
                json_extract(CASE WHEN json_valid(j.payload) THEN j.payload ELSE '{{}}' END,'$.source_code'),
                json_extract(CASE WHEN json_valid(j.payload) THEN j.payload ELSE '{{}}' END,'$.target_code'))) relation
        WHERE j.job_type IN ({_WORKFLOW_JOBS_SQL})
          AND relation.type='text' AND TRIM(relation.value)!=''
    ), latest_jobs AS (
        SELECT video_code,job_type,MAX(id) latest_id
        FROM job_links GROUP BY video_code,job_type
    ), active_job_rollup AS (
        SELECT video_code,COUNT(*) active_job_count,
            SUM(CASE WHEN job_type IN ('push_video','push_source_resources') THEN 1 ELSE 0 END) active_transfer_job_count
        FROM job_links
        WHERE status IN ('queued','running')
        GROUP BY video_code
    ), failed_job_rollup AS (
        SELECT current.video_code,COUNT(*) failed_job_count
        FROM latest_jobs current JOIN job_links j ON j.id=current.latest_id AND j.video_code=current.video_code
        JOIN videos v ON v.code=current.video_code
        LEFT JOIN task_rollup tr ON tr.video_code=v.code
        LEFT JOIN download_tasks latest_source ON latest_source.id=tr.latest_id
        WHERE j.status='failed' AND (
            (j.job_type='verify_mdc_result' AND v.mdc_status='verification_pending') OR
            (j.job_type='organize_video' AND v.download_status='success' AND COALESCE(v.mdc_status,'none') IN ('none','pending','')) OR
            (j.job_type IN ('resolve_collection_main_video','resolve_collection_parts','archive_detected_collection') AND v.mdc_status='collection_review'))
          AND (latest_source.id IS NULL OR
            (j.created_at IS NOT NULL AND latest_source.created_at IS NOT NULL
             AND julianday(j.created_at)>=julianday(latest_source.created_at)))
        GROUP BY current.video_code
    ), base AS (
        SELECT v.id,v.code,v.title,v.actor_name,v.publish_time,v.download_status,
            v.mdc_status,v.in_emby,v.emby_synced_at,v.emby_item_id,v.media_type,v.updated_at,v.created_at,
            (COALESCE(cr.invalid_source,0) OR COALESCE(retained.invalid_source,0)) invalid_candidate_source,
            EXISTS(SELECT 1 FROM mdc_publish_gate gate WHERE lower(gate.owner_code)=lower(v.code)) publish_gate_active,
            CASE WHEN TRIM(COALESCE(v.magnet,'')) != '' THEN 1 ELSE 0 END has_magnet,
            CASE WHEN {subscription_expected_sql('v')} THEN 1 ELSE 0 END subscription_expected,
            COALESCE(s.resource_count,1) resource_count,
            (gs.code IS NOT NULL) group_review_available,
            CASE WHEN COALESCE(v.in_emby,0)=0 AND COALESCE(v.media_type,'movie')!='collection'
                AND COALESCE(v.mdc_status,'none') IN ('none','pending','')
                AND COALESCE(s.resource_count,1)>1 THEN 1 ELSE 0 END shared_review_pending_count,
            COALESCE(cr.pending_count,0)+COALESCE(retained.pending_count,0) leftover_candidate_count,
            COALESCE(retained.pending_count,0) retained_candidate_count,
            COALESCE(sr.source_resource_count,0) source_resource_count,
            CASE WHEN rb.state='review' THEN 1 ELSE 0 END source_review_pending_count,
            COALESCE(sup.supplement_resource_count,0) supplement_resource_count,
            COALESCE(sup.supplement_pending_count,0) supplement_pending_count,
            COALESCE(sup.supplement_stale_count,0) supplement_stale_count,
            COALESCE(sup.supplement_stale_review_count,0) supplement_stale_review_count,
            sup.supplement_review_batch_id,
            COALESCE(uns.supplement_publishable_count,0) supplement_publishable_count,
            uns.supplement_publish_batch_id,
            COALESCE(pub.publication_review_count,0) publication_review_count,
            COALESCE(pub.publication_pending_count,0) publication_pending_count,
            COALESCE(pub.publication_awaiting_emby_count,0) publication_awaiting_emby_count,
            COALESCE(fj.failed_job_count,0) failed_job_count,
            COALESCE(aj.active_job_count,0) active_job_count,
            COALESCE(aj.active_transfer_job_count,0) active_transfer_job_count,
            COALESCE(tr.unconfirmed_transfer_count,0) unconfirmed_transfer_count,
            sc.state source_review_state,
            (SELECT COUNT(DISTINCT current.value) FROM json_each(
                CASE WHEN json_valid(sc.current_identities) THEN
                    CASE WHEN json_type(sc.current_identities)='array' THEN sc.current_identities ELSE '[]' END
                    ELSE '[]' END) current
                WHERE current.type='text' AND current.value!='' AND current.value!=mk.resource_key) source_current_extra_count,
            CASE WHEN decision.decision_id IS NULL AND mk.resource_key!='' AND (
                sc.state IN ('missing','magnet_conflict','redirect','redirect_conflict') OR
                (sc.state='ok' AND EXISTS(SELECT 1 FROM json_each(
                    CASE WHEN json_valid(sc.current_identities) THEN
                        CASE WHEN json_type(sc.current_identities)='array' THEN sc.current_identities ELSE '[]' END
                        ELSE '[]' END) current
                    WHERE current.type='text' AND current.value!='' AND current.value!=mk.resource_key)))
                THEN 1 ELSE 0 END source_change_pending_count,
            COALESCE(tr.attempt_count,0) attempt_count,
            t.id latest_task_id,t.status latest_task_status,t.error_message latest_error,
            t.created_at submitted_at,t.updated_at task_updated_at
        FROM videos v LEFT JOIN task_rollup tr ON tr.video_code=v.code
        LEFT JOIN download_tasks t ON t.id=tr.latest_id
        LEFT JOIN magnet_keys mk ON mk.id=v.id
        LEFT JOIN shared s ON s.resource_key=mk.resource_key
        LEFT JOIN group_sources gs ON gs.code=v.code
        LEFT JOIN candidate_rollup cr ON cr.video_id=v.id AND cr.video_code=v.code
        LEFT JOIN retained_candidate_rollup retained ON retained.video_code=v.code
        LEFT JOIN source_rollup sr ON sr.video_id=v.id
        LEFT JOIN video_resource_batches rb ON rb.video_code=v.code
        LEFT JOIN supplement_rollup sup ON sup.video_id=v.id
        LEFT JOIN unpublished_supplement_rollup uns ON uns.video_id=v.id
        LEFT JOIN publication_rollup pub ON pub.video_id=v.id
        LEFT JOIN failed_job_rollup fj ON fj.video_code=v.code
        LEFT JOIN active_job_rollup aj ON aj.video_code=v.code
        LEFT JOIN source_page_checks sc ON sc.video_id=v.id
        LEFT JOIN source_decision_rollup decision ON decision.video_id=v.id
            AND decision.generation=sc.review_generation AND decision.primary_identity=mk.resource_key
    ), classified AS (
        SELECT *, CASE
            WHEN mdc_status='metadata_conflict' THEN 'metadata_conflict'
            WHEN mdc_status='collection_review' THEN 'review'
            WHEN source_review_pending_count>0 THEN 'source_review'
            WHEN source_change_pending_count>0 THEN 'source_change'
            WHEN publication_review_count>0 THEN 'publication_review'
            WHEN mdc_status='failed' THEN 'mdc_failed'
            WHEN mdc_status NOT IN ('none','pending','ready_for_mdc','verification_pending','success','fallback_cleaned','collection_archived','') AND mdc_status IS NOT NULL THEN 'manual_review'
            WHEN supplement_stale_review_count>0 THEN 'manual_review'
            WHEN failed_job_count>0 THEN 'job_failed'
            WHEN supplement_pending_count>0 THEN 'supplement_review'
            WHEN publication_pending_count>0 THEN 'publication_processing'
            WHEN supplement_publishable_count>0 THEN 'supplement_publish'
            WHEN publication_awaiting_emby_count>0 THEN 'awaiting_supplement_emby'
            WHEN shared_review_pending_count>0 AND leftover_candidate_count>0 THEN 'shared'
            WHEN leftover_candidate_count>0 AND in_emby=1 AND TRIM(COALESCE(emby_item_id,''))!=''
                AND julianday(emby_synced_at) IS NOT NULL AND (invalid_candidate_source=1 OR publish_gate_active=1) THEN 'manual_review'
            WHEN leftover_candidate_count>0 AND in_emby=1 AND TRIM(COALESCE(emby_item_id,''))!=''
                AND julianday(emby_synced_at) IS NOT NULL AND COALESCE(media_type,'movie')='movie'
                AND COALESCE(mdc_status,'none') IN ('success','none','pending','')
                AND COALESCE(download_status,'')!='failed' AND active_job_count=0 AND unconfirmed_transfer_count=0
                THEN 'folded'
            WHEN leftover_candidate_count>0 THEN 'leftovers'
            WHEN mdc_status='verification_pending' THEN 'awaiting_metadata'
            WHEN mdc_status='ready_for_mdc' THEN 'awaiting_mdc'
            WHEN active_job_count>0 THEN 'background_processing'
            WHEN unconfirmed_transfer_count>0 THEN 'transfer_uncertain'
            WHEN media_type='collection' AND mdc_status='collection_archived' THEN 'archived'
            WHEN in_emby=1 THEN 'complete'
            WHEN media_type='collection' THEN 'manual_review'
            WHEN shared_review_pending_count>0 THEN 'shared'
            WHEN download_status='failed' THEN 'transfer_failed'
            WHEN COALESCE(download_status,'pending')!='success' AND has_magnet=0 THEN 'missing_magnet'
            WHEN COALESCE(download_status,'pending')!='success' THEN 'awaiting_transfer'
            WHEN COALESCE(mdc_status,'none') IN ('none','pending','') THEN 'awaiting_file'
            WHEN mdc_status='fallback_cleaned' THEN 'mdc_failed'
            WHEN mdc_status='success' THEN 'awaiting_emby'
            ELSE 'manual_review' END stage FROM base
    )"""


def register_intake_functions(conn):
    # Pure string normalization only; never instantiates a CD2 client.
    conn.create_function('magnet_key', 1, lambda value: CD2Client.magnet_identity(value or '') or '', deterministic=True)
    def safe_candidate(path):
        try:
            return int(CD2Client._normalize_candidate_path(path) == path)
        except (TypeError, ValueError):
            return 0
    conn.create_function('safe_candidate', 1, safe_candidate, deterministic=True)
    def safe_staging(staging, destination):
        if not staging or not destination:
            return 0
        try:
            CD2Client.validate_staging_template(staging, destination, require_code=False)
            return 1
        except (TypeError, ValueError):
            return 0
    conn.create_function('safe_staging', 2, safe_staging, deterministic=True)


def annotate_intake(row):
    item = dict(row)
    item.update({k: v for k, v in META[item['stage']].items() if k != 'id'})
    if item['stage'] == 'leftovers':
        item['reason'] = f"当前资源仍有 {item['leftover_candidate_count']} 个候选文件待确认归属；主片的刮削和入库记录保留。"
    elif item['stage'] == 'supplement_review':
        item['reason'] = f"有 {item['supplement_pending_count']} 条补充资源尚未完成本批审核；原片入库记录保留。"
    elif item['stage'] == 'supplement_publish':
        item['reason'] = f"仍有 {item['supplement_publishable_count']} 个已审核文件尚未正式发布；重复、暂缓及已发布文件不重复计入。"
    elif item['stage'] == 'manual_review' and item.get('supplement_stale_review_count', 0):
        item['reason'] = '尚未完成的补充批次对应旧主资源；现有审核无法直接确认，请先核查主资源和历史批次。'
    item['progress_percent'] = None  # No remote progress snapshot is currently persisted.
    return item

