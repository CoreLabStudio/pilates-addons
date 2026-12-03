# -*- coding: utf-8 -*-
"""The Memberships tab states the registration fee at its product's price.

"Registration €39" was typed into portal_templates.xml, so changing the fee
in the app left the page quoting the old price. The line now reads the
registration product. Driven over HTTP as a real student, because the line
is built in the controller and rendered by the template.

Checked in every language this database has: the price is the same digits
in all three, so this holds on the English-only build too.
"""
import html
import re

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
        self.assertIn('39.50 %s' % self.sym, page, 'a fee with cents lost them: %s' % self._around(page))


@tagged('post_install', '-at_install')
class TestRegistrationCardOnePrice(HttpCase):
    """The registration card quotes one price, written one way.

    The card has two lines that name the fee: "Registration 39 € - free
    with..." and the 30-day sentence under it. They were built by two
    helpers, one reading list_price and writing "€39" in English, the
    other reading the effective price and writing "39 €". Both now read
    _registration_fee_amount(). This reads the rendered card in English,
    Spanish and Catalan and requires every amount on it to be the same
    string, in the "39 €" form, for a whole fee and for one with cents.
    """

    longMessage = False

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        env['ir.config_parameter'].sudo().set_param('fitness.opening_date', '')
        for code in ('es_ES', 'ca_ES'):
            env['res.lang']._activate_and_install_lang(code)
        env['res.lang']._activate_lang('en_US')
        cls.fee = env.ref('fitness_subscriptions.product_matricula').sudo()
        cls.fee.active = True
        cls.sym = (cls.fee.currency_id or env.company.currency_id).symbol
        cls.student = env['res.users'].with_context(no_reset_password=True).create({
            'name': 'Card Student', 'login': 'reg.card.student', 'password': PASSWORD,
            'email': 'reg.card.student@example.invalid',
            'group_ids': [(6, 0, [env.ref('base.group_portal').id,
                                  env.ref('fitness_core.group_fitness_student').id])]})

    def _card(self, lang):
        self.student.sudo().lang = lang
        self.env.registry.clear_cache()
        self.authenticate('reg.card.student', PASSWORD)
        page = self.url_open('/my/packages?tab=subscriptions').text
        start = page.find('class="mv-fee-window"')
        self.assertNotEqual(start, -1, '%s: the 30-day sentence is missing' % lang)
        # From the card's opening tag to its list of benefits.
        start = page.rfind('<div', 0, page.rfind('<p', 0, start))
        end = page.find('<ul', start)
        return html.unescape(page[start:end])

    def _amounts(self, card):
        sym = re.escape(self.sym)
        return re.findall(r'%s\s?\d+(?:[.,]\d+)?|\d+(?:[.,]\d+)?\s?%s' % (sym, sym), card)

    def _check(self, price, expected):
        self.fee.list_price = price
        for lang in ('en_US', 'es_ES', 'ca_ES'):
            card = self._card(lang)
            amounts = self._amounts(card)
            self.assertEqual(len(amounts), 2, '%s: expected the fee twice on the card, got %r in %s'
                             % (lang, amounts, card))
            self.assertEqual(set(amounts), {expected[lang]},
                             '%s: the card quotes %r, expected only %r' % (lang, amounts, expected[lang]))

    def test_a_whole_fee_is_one_price_in_three_languages(self):
        whole = '39 %s' % self.sym
        self._check(39.0, {'en_US': whole, 'es_ES': whole, 'ca_ES': whole})

    def test_a_fee_with_cents_is_one_price_in_three_languages(self):
        self._check(39.5, {'en_US': '39.50 %s' % self.sym,
                           'es_ES': '39,50 %s' % self.sym,
                           'ca_ES': '39,50 %s' % self.sym})

    def test_no_active_fee_product_hides_both_lines(self):
        self.fee.active = False
        self.student.sudo().lang = 'en_US'
        self.authenticate('reg.card.student', PASSWORD)
        page = self.url_open('/my/packages?tab=subscriptions').text
        self.assertIn('What your registration includes', page)
        self.assertNotIn('free with a 3-month membership', page)
        self.assertNotIn('class="mv-fee-window"', page)
