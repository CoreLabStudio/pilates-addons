# -*- coding: utf-8 -*-
"""Both duplicate screens explain themselves, in English, Spanish and Catalan.

Possible duplicates showed rows and a Merge button with no word on what a row
meant or what Merge does; Merge history listed columns nobody had explained.
The help lives where Odoo 19 lets XML carry it: a block on the row form, where
the decision and the button are, and the actions' help, shown on an empty list.

Read in the language the manager works in, because an English-only help on a
screen the studio uses in Spanish is the gap this closes. Whitespace is
collapsed before matching: the arch is wrapped to fit the file.
"""
import re

from odoo.tests import TransactionCase, tagged

SAYS = {
    'form': {
        'en_US': ['This cannot be undone.', 'If you cannot see who the contacts are by name, do not merge.',
                  'What the reason means.', 'Merge is offered only when there are exactly two contacts.'],
        'es_ES': ['No se puede deshacer.', 'no fusiones.', 'Qué quiere decir cada motivo.'],
        'ca_ES': ['No es pot desfer.', 'no els fusionis.', 'Què vol dir cada motiu.'],
    },
    'log_help': {
        'en_US': ['Each row is one merge, made by the system or by a manager.',
                  'zero is normal when the removed contact held nothing.'],
        'es_ES': ['Cada fila es una fusión, hecha por el sistema o por un gestor.'],
        'ca_ES': ['Cada fila és una fusió, feta pel sistema o per un gestor.'],
    },
    'log_list': {
        'en_US': ['Old id'], 'es_ES': ['Id antiguo'], 'ca_ES': ['Id antic'],
    },
}


def flat(text):
    return re.sub(r'\s+', ' ', text or '')


@tagged('post_install', '-at_install')
class TestDuplicateHelpText(TransactionCase):

    longMessage = False

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        for code in ('es_ES', 'ca_ES'):
            cls.env['res.lang']._activate_and_install_lang(code)
        cls.env['res.lang']._activate_lang('en_US')

    def _arch(self, xmlid, lang):
        return flat(self.env.ref(xmlid).with_context(lang=lang).arch)

    def _help(self, xmlid, lang):
        return flat(self.env.ref(xmlid).with_context(lang=lang).help)

    def test_the_form_says_what_merge_does_in_three_languages(self):
        for lang, parts in SAYS['form'].items():
            arch = self._arch('fitness_portal.view_fitness_duplicate_candidate_form', lang)
            for part in parts:
                self.assertIn(part, arch, '%s: the row form does not say %r' % (lang, part))
        # The reason column is the scan's English text in every language, so
        # the explanation keeps those words: a Spanish reader matches them.
        es = self._arch('fitness_portal.view_fitness_duplicate_candidate_form', 'es_ES')
        self.assertIn('<i>clear match</i>: nada impide', es)

    def test_merge_history_explains_its_columns_in_three_languages(self):
        for lang, parts in SAYS['log_help'].items():
            text = self._help('fitness_portal.action_fitness_duplicate_join_log', lang)
            for part in parts:
                self.assertIn(part, text, '%s: Merge history help does not say %r' % (lang, part))
        for lang, parts in SAYS['log_list'].items():
            arch = self._arch('fitness_portal.view_fitness_duplicate_join_log_list', lang)
            for part in parts:
                self.assertIn(part, arch, '%s: the column the help names reads %r nowhere' % (lang, part))
