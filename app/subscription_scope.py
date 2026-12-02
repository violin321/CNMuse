"""Shared subscription-window predicate for the library and workbench."""
from app.actor_identity import root_id_sql

def subscription_expected_sql(video_alias: str = "videos", *, selected_actor: bool = False) -> str:
    """Return the shared SQL predicate for videos covered by a subscription.

    A video is expected when at least one owner identity is subscribed and the
    publication date falls inside one of that identity's source subscriptions.
    A selected actor adds one bound name parameter; a co-star's subscription
    cannot widen the selected person's window.
    Missing publication dates are intentionally included: hiding them would
    create a silent gap in the very backlog this predicate is meant to expose.
    """
    selected = f"""AND EXISTS (
        SELECT 1 FROM actors selected_subscription_actor JOIN (
            SELECT id actor_id,name FROM actors UNION SELECT actor_id,name FROM actor_source_aliases
        ) selected_name ON selected_name.actor_id=selected_subscription_actor.id
        WHERE selected_name.name = ?
          AND {root_id_sql('selected_subscription_actor')} = {root_id_sql('subscription_actor')}
    )""" if selected_actor else ''
    return f"""EXISTS (
        SELECT 1
        FROM actors subscription_source_actor
        JOIN actors subscription_actor
          ON {root_id_sql('subscription_source_actor')} = {root_id_sql('subscription_actor')}
        WHERE subscription_source_actor.id IN (
            SELECT subscription_va.actor_id FROM video_actors subscription_va
              WHERE subscription_va.video_id = {video_alias}.id
            UNION
            SELECT current_source.id FROM actors current_source
              WHERE current_source.name = {video_alias}.actor_name
            UNION
            SELECT historical_source.actor_id FROM actor_source_aliases historical_source
              WHERE historical_source.name = {video_alias}.actor_name
          )
          AND subscription_actor.is_subscribed = 1
          AND COALESCE({video_alias}.media_type, 'movie') != 'collection'
          {selected}
          AND (
              subscription_actor.subscription_start_date IS NULL
              OR TRIM(subscription_actor.subscription_start_date) = ''
              OR subscription_actor.subscription_start_date = 'all'
              OR {video_alias}.publish_time IS NULL
              OR TRIM({video_alias}.publish_time) = ''
              OR DATE({video_alias}.publish_time) >= DATE(subscription_actor.subscription_start_date)
          )
    )"""

