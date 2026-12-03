# -*- coding: utf-8 -*-
from odoo import api, fields, models


class SaleOrderLine(models.Model):
    _inherit = 'sale.order.line'

    @api.depends('order_id.next_invoice_date', 'recurring_invoice')
    def _compute_invoice_status(self):
        """A paid membership that has not started yet is Fully Invoiced (B3-21).

        Odoo marks every line of a subscription whose start date is still in
        the future as "Nothing to Invoice", whether or not its first period
        has been invoiced. A renewal starts on the day the old plan ends, so
        one paid at the desk a few days early read "Nothing to Invoice" - and
        the status is stored and only recomputed when the billing date moves,
        so it kept saying so after the start day came, until the next bill.
        The desk read it as unpaid.

        Narrow on purpose: only a priced recurring line that has already been
        invoiced for a period still to come. A future membership nobody has
        billed yet keeps Odoo's "Nothing to Invoice", and so does a free one.
        """
        super()._compute_invoice_status()
        today = fields.Date.today()
        for line in self:
            order = line.order_id
            if (line.invoice_status == 'no'
                    and line.recurring_invoice
                    and order.is_subscription
                    and line.state == 'sale'
                    and order.start_date and order.start_date > today
                    and line.last_invoiced_date
                    and order.next_invoice_date and order.next_invoice_date > today
                    and not (order.currency_id or self.env.company.currency_id
                             ).is_zero(line.price_subtotal)):
                line.invoice_status = 'invoiced'
