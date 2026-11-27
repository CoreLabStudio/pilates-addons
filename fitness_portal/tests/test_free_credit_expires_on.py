# -*- coding: utf-8 -*-
"""Free classes given: a membership row's "Expires on" is her last paid day.

The column read the credit line's validity date for every row. A pack has
one; a membership is a recurring order whose last day is the shared
last-paid-day rule (_fitness_paid_up_to and its SQL twin), the one the
member's card reads for "Valid until" and the Renewals list reads for
"Paid up to". So a membership row now takes that rule, and a pack row
keeps its line's date.
"""
from datetime import timedelta

from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestFreeCreditExpiresOn(TransactionCase):

    longMessage = False

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        env['ir.config_parameter'].sudo().set_param('fitness.opening_date', '')
        Users = env['res.users'].with_context(no_reset_password=True)
        cls.manager = Users.create({
            'name': 'Expiry Manager', 'login': 'expiry.manager@example.invalid',
            'group_ids': [(6, 0, [env.ref('base.group_user').id,
                                  env.ref('fitness_core.group_fitness_manager').id])],
        })
        cls.student = Users.create({
            'name': 'Expiry Student', 'login': 'expiry.student@example.invalid',
            'email': 'expiry.student@example.invalid',
            'group_ids': [(6, 0, [env.ref('base.group_portal').id,
                                  env.ref('fitness_core.group_fitness_student').id])],
        })
        cls.pack = env['product.template'].create({
            'name': 'Expiry Pack 5', 'list_price': 70.0, 'type': 'service',
            'sale_ok': True, 'fitness_is_package': True,
            'fitness_class_count': 5, 'fitness_validity_days': 90,
            'fitness_class_type': 'barre', 'fitness_session_type': 'group',
        })
        cls.membership = env['product.template'].create({
            'name': 'Expiry Membership', 'list_price': 95.0, 'type': 'service',
            'sale_ok': True, 'fitness_is_subscription_plan': True,
            'recurring_invoice': True, 'fitness_class_type': 'barre',
            'fitness_session_type': 'group', 'weekly_class_allowance': 2,
        })
        cls.plan = env.ref('sale_subscription.subscription_plan_month')

    def _give(self, **vals):
        vals.update({'student_id': self.student.partner_id.id, 'reason': 'Expiry test'})
        self.env['fitness.gift.wizard'].with_user(self.manager).create(vals).action_give()
        self.env.flush_all()
        self.env.invalidate_all()
        return self.env['fitness.free.credit.report'].sudo().search([
            ('student_id', '=', self.student.partner_id.id),
            ('given_type', '=', 'membership' if vals['gift_type'] == 'membership' else 'package')])

    def test_a_given_membership_expires_on_her_last_paid_day(self):
        row = self._give(gift_type='membership', product_id=self.membership.id, plan_id=self.plan.id)
        self.assertEqual(len(row), 1, 'fixture: one membership row')
        order = row.order_id
        last = order._fitness_paid_up_to()
        self.assertTrue(last, 'fixture: a given membership has a last paid day')
        self.assertEqual(row.expires_on, last,
                         'Expires on is not the day the card says it is valid until')
        # The plan is one month: the gift runs to the day before the same
        # date next month, not to whatever the credit line carries.
        self.assertEqual(last, order.start_date + self.plan.billing_period - timedelta(days=1))

    def test_a_given_pack_keeps_its_own_expiry(self):
        row = self._give(gift_type='package', product_id=self.pack.id)
        self.assertEqual(len(row), 1, 'fixture: one pack row')
        self.assertTrue(row.order_line_id.fitness_validity_end_date, 'fixture: the pack has a validity date')
        self.assertEqual(row.expires_on, row.order_line_id.fitness_validity_end_date,
                         'a pack row lost its own validity date')
