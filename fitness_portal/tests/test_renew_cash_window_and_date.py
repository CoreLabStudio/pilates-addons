# -*- coding: utf-8 -*-
"""Renew (cash): hidden outside its window (B3-22), and the right "paid up to" day (B3-23).

B3-22. The button showed on every running membership and asked "Take the
next period's payment in cash?" before refusing outside the window. It is
now shown only on the days the renewal would go through - the same window
as the student's shop - or on a closed membership.

B3-23. After a renewal the desk was told "<who> is paid up to <first unpaid
day>": a period paid 1 Nov - 30 Nov read "paid up to 2026-12-01". It now
names her last paid day, written as a date in the manager's language.

The clock is pinned: the window is counted from the billing date, so a test
reading the real today would pass or fail by the calendar.
"""
from datetime import date, datetime

from odoo.tests import TransactionCase, common, tagged
from odoo.tools import format_date

from odoo.addons.fitness_subscriptions.models.renewal import RENEWAL_WINDOW_PARAM


def at(day):
    """10:00 UTC on `day` - midday in Madrid, nowhere near a date change."""
    return datetime(day.year, day.month, day.day, 10, 0, 0)


START = date(2026, 10, 1)
NEXT = date(2026, 11, 1)          # month one paid: the first unpaid day


@tagged('post_install', '-at_install')
class TestRenewCashWindowAndDate(TransactionCase):

    longMessage = False

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        G = env.ref
        ICP = env['ir.config_parameter'].sudo()
        ICP.set_param('fitness.opening_date', '')
        ICP.set_param(RENEWAL_WINDOW_PARAM, '7')
        Users = env['res.users'].with_context(no_reset_password=True)
        cls.manager = Users.create({
            'name': 'RW Manager', 'login': 'rw.manager@example.invalid', 'lang': 'en_US',
            'group_ids': [(6, 0, [G('base.group_user').id,
                                  G('fitness_core.group_fitness_manager').id])]})
        cls.student = Users.create({
            'name': 'RW Student', 'login': 'rw.student@example.invalid',
            'email': 'rw.student@example.invalid', 'lang': 'en_US',
            'group_ids': [(6, 0, [G('base.group_portal').id,
                                  G('fitness_core.group_fitness_student').id])]})
        cls.month = G('sale_subscription.subscription_plan_month')
        cls.product = G('fitness_subscriptions.product_barre_ilimitado')

    def _month_one_paid(self):
        with common.freeze_time(at(START)):
            so = self.env['sale.order'].create({
                'partner_id': self.student.partner_id.id,
                'plan_id': self.month.id, 'start_date': START})
            self.env['sale.order.line'].create({
                'order_id': so.id, 'product_uom_qty': 1,
                'product_id': self.product.product_variant_ids[:1].id})
            so.with_context(skip_fitness_notification=True).action_confirm()
            so._create_invoices().action_post()
        self.assertEqual(so.next_invoice_date, NEXT,
                         'fixture: month one paid must leave the next bill on 1 Nov')
        return so

    def _open(self, so, day):
        with common.freeze_time(at(day)):
            so.invalidate_recordset(['fitness_renew_cash_open'])
            return so.with_user(self.manager).fitness_renew_cash_open

    # ── B3-22 ───────────────────────────────────────────────────────────────

    def test_renew_cash_is_offered_only_inside_the_window(self):
        so = self._month_one_paid()
        self.assertFalse(self._open(so, date(2026, 10, 10)),
                         'Renew (cash) is offered three weeks before the bill')
        self.assertFalse(self._open(so, date(2026, 10, 24)),
                         'Renew (cash) is offered the day before the window opens')
        self.assertTrue(self._open(so, date(2026, 10, 25)),
                        'Renew (cash) is hidden on the day the window opens')
        self.assertTrue(self._open(so, date(2026, 10, 31)),
                        'Renew (cash) is hidden on the last paid day')

    def test_the_button_follows_the_window(self):
        arch = self.env.ref('fitness_portal.view_sale_order_form_fitness_renewal').arch_db
        button = arch[arch.index('name="action_fitness_renew_cash"'):]
        button = button[:button.index('/>')]
        self.assertIn('fitness_renew_cash_open', button,
                      'the Renew (cash) button does not read the window')

    def test_a_closed_membership_is_still_renewable(self):
        so = self._month_one_paid()
        so.subscription_state = '6_churn'
        self.assertTrue(self._open(so, date(2026, 11, 20)),
                        'a closed membership lost its Renew (cash)')
        # Closed with an end date before its next bill - how the daily job
        # leaves a plan with an end date. The action renews it; the button
        # must show.
        so.end_date = date(2026, 10, 31)
        self.assertTrue(self._open(so, date(2026, 11, 20)),
                        'a closed membership with an end date lost its Renew (cash)')

    # ── B3-23 ───────────────────────────────────────────────────────────────

    def test_paid_up_to_names_her_last_paid_day(self):
        so = self._month_one_paid()
        with common.freeze_time(at(date(2026, 10, 28))):
            result = so.with_user(self.manager).action_fitness_renew_cash()
        so.invalidate_recordset(['next_invoice_date'])
        self.assertEqual(so.next_invoice_date, date(2026, 12, 1),
                         'fixture: the renewal must pay November')
        message = result['params']['message']
        last_paid = format_date(self.env, date(2026, 11, 30))
        self.assertIn('paid up to %s.' % last_paid, message,
                      'the desk is not told her last paid day: %r' % message)
        self.assertNotIn('2026-12-01', message,
                         'the desk is told the first unpaid day: %r' % message)

    def test_the_desk_is_told_the_day_the_renewals_list_shows(self):
        # One definition of her last paid day: the message calls the shared
        # _fitness_paid_up_to(), the Renewals list embeds its SQL twin. A
        # second calculation here is how the desk and the list disagree.
        so = self._month_one_paid()
        with common.freeze_time(at(date(2026, 10, 28))):
            result = so.with_user(self.manager).action_fitness_renew_cash()
        so.invalidate_recordset(['next_invoice_date'])
        self.env.flush_all()
        row = self.env['fitness.renewal.report'].sudo().search(
            [('order_ref', '=', so.name)])
        self.assertEqual(len(row), 1, 'fixture: the membership is one Renewals row')
        self.assertEqual(row.paid_up_to, so._fitness_paid_up_to(),
                         'the Renewals list and the helper disagree')
        self.assertIn('paid up to %s.' % format_date(self.env, row.paid_up_to),
                      result['params']['message'],
                      'the desk is not told the day the Renewals list shows')
