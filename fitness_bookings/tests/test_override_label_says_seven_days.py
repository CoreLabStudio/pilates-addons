# -*- coding: utf-8 -*-
"""The manager override says what it skips: the 7-day booking window.

It was labelled "Manager Override: Skip 24h Window" long after booking
opened seven days ahead, and it sits on the booking form beside the cancel
buttons, so it read as a cancellation override. The label and the help now
take their number from BOOKING_WINDOW_DAYS, and are in Spanish and Catalan.
"""
from odoo.tests import TransactionCase, tagged

from odoo.addons.fitness_bookings.models.fitness_booking import BOOKING_WINDOW_DAYS

FIELD = 'manager_override_timewindow'
SAYS = {
    'en_US': ('Skip the %d-day booking window', 'more than %d days ahead'),
    'es_ES': ('ventana de reserva de %d días', 'más de %d días de antelación'),
    'ca_ES': ('finestra de reserva de %d dies', 'més de %d dies d\'antelació'),
}
CREDIT = ('credit', 'crédito', 'crèdit')


@tagged('post_install', '-at_install')
class TestOverrideLabelSaysSevenDays(TransactionCase):

    longMessage = False

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        for code in ('es_ES', 'ca_ES'):
            cls.env['res.lang']._activate_and_install_lang(code)
        cls.env['res.lang']._activate_lang('en_US')

    def _label_and_help(self, lang):
        field = self.env['ir.model.fields'].with_context(lang=lang)._get('fitness.booking', FIELD)
        return field.field_description, field.help or ''

    def test_the_label_and_help_name_the_booking_window(self):
        self.assertEqual(BOOKING_WINDOW_DAYS, 7, 'fixture: the studio books seven days ahead')
        for lang, (label_part, help_part) in SAYS.items():
            label, help_text = self._label_and_help(lang)
            self.assertIn(label_part % BOOKING_WINDOW_DAYS, label, '%s label: %r' % (lang, label))
            self.assertIn(help_part % BOOKING_WINDOW_DAYS, help_text, '%s help: %r' % (lang, help_text))
            self.assertNotIn('24', label, '%s label still says 24: %r' % (lang, label))

    def test_the_help_is_not_about_credits(self):
        # The wrong idea the old label gave: a cancellation and credit override.
        for lang in SAYS:
            _label, help_text = self._label_and_help(lang)
            for word in CREDIT:
                self.assertNotIn(word, help_text.lower(), '%s help mentions %r: %r' % (lang, word, help_text))
