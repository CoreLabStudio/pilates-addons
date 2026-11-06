# -*- coding: utf-8 -*-
"""The Memberships tab states the registration fee at its product's price.

"Registration €39" was typed into portal_templates.xml, so changing the fee
in the app left the page quoting the old price. The line now reads the
registration product. Driven over HTTP as a real student, because the line
is built in the controller and rendered by the template.

Checked in every language this database has: the price is the same digits
in all three, so this holds on the English-only build too.
"""
from odoo.tests import HttpCase, tagged

PASSWORD = 'reg-price-Pw-2026'


@tagged('post_install', '-at_install')
class TestRegistrationPriceFromProduct(HttpCase):

    longMessage = False

    def setUp(self):
        super().setUp()
        self.env['ir.config_parameter'].sudo().set_param('fitness.opening_date', '')
        self.student = self.env['res.users'].with_context(no_reset_password=True).create({
            'name': 'Reg Student', 'login': 'reg.price.student', 'password': PASSWORD,
            'email': 'reg.price.student@example.invalid',
            'group_ids': [(6, 0, [self.env.ref('base.group_portal').id,
                                  self.env.ref('fitness_core.group_fitness_student').id])]})
        self.fee = self.env.ref('fitness_subscriptions.product_matricula').sudo()
        # The studio's is the euro; a fresh database may carry another.
        self.sym = (self.fee.currency_id or self.env.company.currency_id).symbol

    def _langs(self):
        installed = dict(self.env['res.lang'].get_installed())
        return [code for code in ('en_US', 'es_ES', 'ca_ES') if code in installed]

    @staticmethod
    def _around(page):
        i = page.find('registration')
        return page[max(0, i - 200):i + 600] if i >= 0 else page[:300]

    def _page(self, lang):
        self.student.sudo().lang = lang
        self.env.registry.clear_cache()
        self.authenticate('reg.price.student', PASSWORD)
        return self.url_open('/my/packages?tab=subscriptions').text

    def test_the_line_quotes_the_products_price(self):
        self.fee.list_price = 45.0
        for lang in self._langs():
            page = self._page(lang)
            self.assertTrue(('%s45' % self.sym) in page or ('45 %s' % self.sym) in page,
                            '%s: the registration line does not quote 45: %s' % (lang, self._around(page)))
            self.assertNotIn('Registration €39', page, '%s: the typed €39 is still shown' % lang)
            self.assertNotIn('39 €', page, '%s: the typed 39 € is still shown' % lang)

    def test_cents_are_kept(self):
        self.fee.list_price = 39.5
        page = self._page('en_US')
        self.assertIn('%s39.50' % self.sym, page, 'a fee with cents lost them: %s' % self._around(page))
