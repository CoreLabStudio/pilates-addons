# -*- coding: utf-8 -*-
"""B3-8: the manager dashboard writes days and months in her language.

The week view's day column and the unread messages' time were spelled with
strftime, which uses the server's locale: "Fri 06" and "06 Nov 17:00" for a
Spanish or Catalan manager. They now go through babel in the language the
dashboard is read in.

In fitness_portal because the messages card reads its conversations, which
live here. The clock is pinned to a Wednesday so "this week" holds Friday.
The expected words come from babel itself, so the test checks the language
used rather than one spelling of it.
"""
from datetime import date, datetime, timedelta

import pytz
from babel.dates import format_date as babel_date, format_datetime as babel_datetime

from odoo.tests import TransactionCase, common, tagged

NOW = datetime(2026, 11, 4, 9, 0, 0)            # Wednesday, 10:00 Madrid
FRIDAY_CLASS = datetime(2026, 11, 6, 16, 0, 0)  # Friday, 17:00 Madrid
MADRID = pytz.timezone('Europe/Madrid')
LOCALE = {'es_ES': 'es_ES', 'ca_ES': 'ca_ES'}


@tagged('post_install', '-at_install')
class TestDashboardDatesInLanguage(TransactionCase):

    longMessage = False

    def setUp(self):
        super().setUp()
        freezer = common.freeze_time(NOW)
        freezer.start()
        self.addCleanup(freezer.stop)
        self.env['ir.config_parameter'].sudo().set_param('fitness.opening_date', '')
        for code in LOCALE:
            self.env['res.lang']._activate_lang(code)
        # The card counts the whole calendar; on a restore that is the
        # studio's real week. Cleared so the week belongs to the test.
        self.env['calendar.event'].search([('is_fitness_class', '=', True)]).active = False
        self.env['fitness.studio.conversation'].search([]).unlink()
        ctype = self.env['fitness.class.type'].create({
            'name': 'Lang Barre', 'classroom_type': 'barre', 'duration': 45,
            'level': 'all', 'session_type': 'group'})
        self.env['calendar.event'].create({
            'name': 'Late class', 'start': FRIDAY_CLASS,
            'stop': FRIDAY_CLASS + timedelta(minutes=45),
            'class_type_id': ctype.id, 'is_fitness_class': True, 'capacity': 8})
        student = self.env['res.users'].with_context(no_reset_password=True).create({
            'name': 'Lang Student', 'login': 'lang.dash.student@example.invalid',
            'group_ids': [(6, 0, [self.env.ref('base.group_portal').id,
                                  self.env.ref('fitness_core.group_fitness_student').id])]})
        self.conv = self.env['fitness.studio.conversation'].create({
            'user_id': student.id, 'partner_id': student.partner_id.id, 'role': 'student'})
        self.env['fitness.studio.message'].create({
            'conversation_id': self.conv.id, 'author_id': student.id,
            'body': 'Can I move my Friday class?'})
        self.env.flush_all()
        self.conv.invalidate_recordset()

    def _dashboard(self, lang):
        return self.env['fitness.admin.dashboard'].with_context(lang=lang).create(
            {'classes_range': 'week'})

    def test_the_week_view_names_the_day_in_her_language(self):
        for lang, locale in LOCALE.items():
            html = self._dashboard(lang).preview_classes_html or ''
            mine = babel_date(date(2026, 11, 6), 'EEE d', locale=locale)
            english = babel_date(date(2026, 11, 6), 'EEE d', locale='en_US')
            self.assertIn(mine, html, '%s: the day is not written "%s"' % (lang, mine))
            self.assertNotIn(english, html, '%s: the day is written in English' % lang)
            self.assertNotEqual(mine, english)

    def test_unread_messages_carry_a_time_in_her_language(self):
        self.assertTrue(self.conv.has_unread, 'fixture: the conversation must be unread')
        local = pytz.utc.localize(self.conv.last_activity).astimezone(MADRID)
        for lang, locale in LOCALE.items():
            html = self._dashboard(lang).preview_messages_html or ''
            mine = babel_datetime(local, 'd MMM HH:mm', locale=locale)
            english = babel_datetime(local, 'd MMM HH:mm', locale='en_US')
            self.assertIn(mine, html, '%s: the time is not written "%s"' % (lang, mine))
            self.assertNotIn(english, html, '%s: the time is written in English' % lang)
