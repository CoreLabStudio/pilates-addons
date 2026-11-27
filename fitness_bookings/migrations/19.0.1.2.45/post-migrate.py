"""Let the override's new Spanish and Catalan label land on an upgrade.

The manager override was labelled "Manager Override: Skip 24h Window"; it
now says it skips the 7-day booking window. The English label is rewritten
when the field is reflected, but the database already holds the old Spanish
and Catalan labels ("... ventana de 24 h", "... finestra de 24 h") and Odoo
never overwrites an existing translation - so an upgraded studio would keep
reading "24 h" in both languages while a fresh install reads "7 días".

Translations are loaded after this step, so removing the stale value is
enough: the module's .po fills the gap. Only a value that is still our own
old wording is removed; anything the studio typed itself is left alone.
The help was never translated, but a copy of the old English help in a
language key is removed the same way.

Fresh installs are skipped: nothing stale to clear.
"""
import logging

_logger = logging.getLogger(__name__)

OLD_LABEL = {
    'es_ES': 'Excepción de gestor: omitir ventana de 24 h',
    'ca_ES': 'Excepció de gestor: ometre finestra de 24 h',
}
OLD_HELP = ("Ticking this allows a manager to book a class more than 24 hours in "
            "advance. Does NOT bypass capacity, weekly cap, discipline-match, "
            "duplicate, overlap, or the 2-hour cancellation rule.")


def migrate(cr, version):
    if not version:
        return
    for lang, old in OLD_LABEL.items():
        for column, stale in (('field_description', old), ('help', OLD_HELP)):
            cr.execute(f"""
                UPDATE ir_model_fields
                   SET {column} = {column} - %s
                 WHERE model = 'fitness.booking'
                   AND name = 'manager_override_timewindow'
                   AND {column} ->> %s = %s
            """, (lang, lang, stale))
            if cr.rowcount:
                _logger.info("[OVERRIDE LABEL] cleared the stale %s %s", lang, column)
