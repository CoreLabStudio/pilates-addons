# -*- coding: utf-8 -*-
"""B3-21: a paid membership that starts later is not "Nothing to Invoice".

A renewal starts on the day the old plan ends. Paid at the desk a few days
early, Odoo listed it as "Nothing to Invoice" - its rule for any line whose
subscription has not started - and kept the stored status after the start
day came, until the next bill. The desk read it as unpaid (S00007, 15 Oct).

The clock is pinned: "starts later" is measured against today.
"""
from datetime import date, datetime

from odoo.tests import TransactionCase, common, tagged


def at(day):
    return datetime(day.year, day.month, day.day, 10, 0, 0)


PAID_ON = date(2026, 10, 28)
STARTS = date(2026, 11, 1)


@tagged('post_install', '-at_install')
class TestFutureStartInvoiceStatus(TransactionCase):

    longMessage = False

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env['ir.config_parameter'].sudo().set_param('fitness.opening_date', '')
        cls.partner = cls.env['res.partner'].create({
            'name': 'Future Start', 'email': 'future.start@example.invalid'})
        cls.month = cls.env.ref('sale_subscription.subscription_plan_month')
        cls.product = cls.env.ref('fitness_subscriptions.product_barre_ilimitado')

    def _membership_starting(self, starts):
        so = self.env['sale.order'].create({
            'partner_id': self.partner.id, 'plan_id': self.month.id,
            'start_date': starts})
        self.env['sale.order.line'].create({
            'order_id': so.id, 'product_uom_qty': 1,
            'product_id': self.product.product_variant_ids[:1].id})
        so.with_context(skip_fitness_notification=True).action_confirm()
        return so

    def test_paid_before_it_starts_reads_fully_invoiced(self):
        with common.freeze_time(at(PAID_ON)):
            so = self._membership_starting(STARTS)
            so._create_invoices().action_post()
            self.env.flush_all()
            so.invalidate_recordset(['invoice_status'])
            so.order_line.invalidate_recordset(['invoice_status'])
            self.assertEqual(so.order_line.invoice_status, 'invoiced',
                             'a membership paid before its start reads "Nothing to Invoice"')
            self.assertEqual(so.invoice_status, 'invoiced')
        with common.freeze_time(at(STARTS)):
            so.invalidate_recordset(['invoice_status'])
            self.assertEqual(so.invoice_status, 'invoiced',
                             'on its first day it still reads "Nothing to Invoice"')

    def test_not_billed_yet_keeps_nothing_to_invoice(self):
        with common.freeze_time(at(PAID_ON)):
            so = self._membership_starting(STARTS)
            self.assertEqual(so.invoice_status, 'no',
                             'a future membership nobody has billed changed status')
