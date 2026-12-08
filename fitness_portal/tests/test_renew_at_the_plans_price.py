# -*- coding: utf-8 -*-
"""A membership is renewed on the plan as it is sold today.

The opening promos ended on 7 Dec 2026: six plans were renamed and repriced
in place, and the promo of "1 Barre + 1 Reformer" was taken off sale beside
the normal plan. The app then renewed the six at the new price, but the
desk's Renew (cash) billed the old order line - old price, old name - and a
member on the retired plan could not renew at all: buying the normal one
started it that day, over days she had paid for, and she was still told her
membership had ended.

Pinned here, on 15 Dec 2026, the first day a membership paid to 17 Dec can
be renewed, with invented members only.
"""
import re
from datetime import date, datetime, timedelta

from dateutil.relativedelta import relativedelta

from odoo.exceptions import UserError
from odoo.tests import HttpCase, TransactionCase, common, tagged

START = date(2026, 11, 18)
NEXT = date(2026, 12, 18)
OPENS = date(2026, 12, 15)
PW = 'Plan-price-26'
PROMO = re.compile(r'promo|apertura|obertura|opening', re.I)
S = 'fitness_subscriptions.product_'
LANGS = ('en_US', 'es_ES', 'ca_ES')
# xml id, fixed class, promo price, normal price, normal name
REPRICED = (
    ('reformer_mensual_1', True, 70.0, 80.0, 'Reformer Fixed Class 1'),
    ('reformer_mensual_2', True, 130.0, 150.0, 'Reformer Fixed Class 2'),
    ('reformer_mensual_3', True, 190.0, 210.0, 'Reformer Fixed Class 3'),
    ('barre_clase_fija_1', True, 65.0, 75.0, 'Barre Fixed Class 1'),
    ('barre_clase_fija_2', True, 120.0, 136.0, 'Barre Fixed Class 2'),
    ('barre_ilimitado_promo', False, 170.0, 200.0, 'Barre Unlimited'),
)


def at(day):
    """10:00 UTC on `day`: 11:00 in Madrid, nowhere near a date change."""
    return datetime(day.year, day.month, day.day, 10, 0)


class PlanPriceFixture:

    @classmethod
    def _fixture(cls):
        env = cls.env
        G = env.ref
        for code in ('es_ES', 'ca_ES'):
            env['res.lang']._activate_and_install_lang(code)
        env['res.lang']._activate_lang('en_US')
        ICP = env['ir.config_parameter'].sudo()
        ICP.set_param('fitness.opening_date', '')
        ICP.set_param('fitness.renewal_window_days', '3')
        ICP.set_param('fitness.close_grace_days', '0')
        if not env['account.journal'].search(
                [('type', '=', 'cash'), ('company_id', '=', env.company.id)]):
            env['account.journal'].create({
                'name': 'PP Cash', 'code': 'PPC', 'type': 'cash', 'company_id': env.company.id})
        Users = env['res.users'].with_context(no_reset_password=True)
        cls.manager = Users.create({
            'name': 'PP Manager', 'login': 'pp.manager@example.invalid', 'lang': 'en_US',
            'group_ids': [(6, 0, [G('base.group_user').id,
                                  G('fitness_core.group_fitness_manager').id])]})
        cls.teacher = Users.create({
            'name': 'PP Teacher', 'login': 'pp.teacher@example.invalid',
            'group_ids': [(6, 0, [G('base.group_user').id,
                                  G('fitness_core.group_fitness_teacher').id])]})
        cls.month = G('sale_subscription.subscription_plan_month')
        cls.quarter = G('fitness_subscriptions.subscription_plan_quarter')
        for xid, fixed, promo, _normal, name in REPRICED:
            cls._set(G(S + xid), name + ' (Opening promo)', promo, True)
            G(S + xid).fitness_is_clase_fija = fixed
        # The retired plan was made by hand, beside the normal one.
        cls.combo = G(S + 'combo_week_1_1')
        cls._set(cls.combo, '1 Barre + 1 Reformer per week', 145.0, True)
        cls.retired = cls.combo.copy()
        cls._set(cls.retired, '1 Barre + 1 Reformer per week (Opening promo)', 130.0, True)
        cls.seq = 0

    @classmethod
    def _set(cls, product, name, price, sale_ok):
        for lang in LANGS:
            product.with_context(lang=lang).name = name
        product.write({'active': True, 'list_price': price, 'sale_ok': sale_ok,
                       'fitness_promo_first_cycle_bonus': 0})

    def _end_the_promos(self):
        """What was done on production on 7 Dec."""
        for xid, _fixed, _promo, normal, name in REPRICED:
            self._set(self.env.ref(S + xid), name, normal, True)
        self._set(self.retired, self.retired.name, 145.0, False)
        self.env.flush_all()

    def _member(self, product, price=None, plan=None, lang='en_US', start=START,
                billed=True, **vals):
        type(self).seq += 1
        plan = plan or self.month
        with common.freeze_time(at(start)):
            user = self.env['res.users'].with_context(no_reset_password=True).create({
                'name': 'PP Member %d' % self.seq, 'login': 'pp.m%d@example.invalid' % self.seq,
                'email': 'pp.m%d@example.invalid' % self.seq, 'password': PW, 'lang': lang,
                'group_ids': [(6, 0, [self.env.ref('base.group_portal').id,
                                      self.env.ref('fitness_core.group_fitness_student').id])]})
            order = self.env['sale.order'].create(dict({
                'partner_id': user.partner_id.id, 'plan_id': plan.id, 'start_date': start}, **vals))
            order.flush_recordset()
            lines = product.fitness_order_line_vals(user.partner_id, plan=plan, period_price=price)
            fee = self.env.ref(S + 'matricula').product_variant_ids.ids
            order.write({'order_line': [(0, 0, v) for v in lines if v['product_id'] not in fee]})
            order.with_context(skip_fitness_notification=True).action_confirm()
            if billed:
                order._create_invoices().action_post()
                self.assertEqual(order.next_invoice_date, start + plan.billing_period,
                                 'fixture: one period paid')
        return user, order

    def _renew(self, order, day=OPENS, lang='en_US'):
        with common.freeze_time(at(day)):
            res = order.with_user(self.manager).with_context(lang=lang).action_fitness_renew_cash()
        self.env.flush_all()
        self.env.invalidate_all()
        return res, self._orders(order) - order

    def _orders(self, order):
        return self.env['sale.order'].search([
            ('partner_id', '=', order.partner_id.id), ('is_subscription', '=', True)])

    def _close_job(self, day):
        with common.freeze_time(at(day)):
            self.env['sale.order']._cron_fitness_close_ended_memberships()

    def _told_ended(self, user):
        return self.env['fitness.notification'].search_count([
            ('user_id', '=', user.id), ('notification_type', '=', 'membership_expired')])

    def _classes(self, weekday='mon'):
        room = self.env['fitness.classroom'].create({
            'name': 'PP Room %s' % weekday, 'classroom_type': 'barre', 'capacity': 2})
        ctype = self.env['fitness.class.type'].create({
            'name': 'PP Class %s' % weekday, 'classroom_type': 'barre', 'session_type': 'group',
            'level': 'all', 'classroom_id': room.id})
        with common.freeze_time(at(START)):
            sched = self.env['fitness.class.schedule'].create({
                'name': 'PP weekly', 'class_type_id': ctype.id, 'classroom_id': room.id,
                'weekday': weekday, 'start_time': 19.0, 'duration': 1.0, 'date_start': START,
                'horizon_weeks': 10, 'teacher_user_id': self.teacher.id})
            sched.action_generate()
        return self.env['calendar.event'].search(
            [('recurrence_id', '=', sched.recurrence_id.id)], order='start')

    def _old_is_untouched(self, order, lines):
        self.assertEqual([(l.name, l.price_unit) for l in order.order_line], lines,
                         'the old order line was changed')


@tagged('post_install', '-at_install')
class TestRenewCashAtThePlansPrice(PlanPriceFixture, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._fixture()

    # ── the six repriced plans ──────────────────────────────────────────────

    def test_each_former_promo_renews_at_the_normal_price_and_name(self):
        held = []
        for xid, _fixed, promo, normal, name in REPRICED:
            for plan, months in ((self.month, 1), (self.quarter, 3)):
                _u, old = self._member(self.env.ref(S + xid), plan=plan,
                                       start=NEXT - relativedelta(months=months))
                self.assertAlmostEqual(old.order_line[:1].price_unit, promo * months,
                                       msg='fixture: promo price')
                held.append((old, plan, normal * months, name))
        self._end_the_promos()
        for old, plan, price, name in held:
            with self.subTest(plan=name, period=plan.name):
                lines = [(l.name, l.price_unit) for l in old.order_line]
                self.assertTrue(PROMO.search(lines[0][0]), 'fixture: the old line says promo')
                _res, new = self._renew(old)
                self.assertEqual(len(new), 1, 'no new order carries the membership on')
                self.assertAlmostEqual(sum(new.order_line.mapped('price_unit')), price,
                                       msg='not the normal price')
                self.assertEqual(new.plan_id, plan)
                texts = new.order_line.mapped('name') + new.invoice_ids.invoice_line_ids.mapped('name')
                self.assertTrue(all(t.startswith(name) for t in texts), texts)
                self.assertFalse([t for t in texts if PROMO.search(t)], 'the renewal says promo')
                self.assertEqual(new.start_date, NEXT, 'it does not start the day the old one ends')
                self.assertEqual(new.next_invoice_date, NEXT + plan.billing_period)
                self.assertEqual(old.end_date, NEXT - timedelta(days=1))
                self.assertEqual(old.next_invoice_date, NEXT, 'the old membership was billed again')
                self.assertEqual(len(new.invoice_ids), 1)
                self.assertIn(new.invoice_ids.payment_state, ('paid', 'in_payment'))
                self._old_is_untouched(old, lines)

    def test_the_desk_is_told_the_amount_in_each_language(self):
        words = {'en_US': 'taken in cash', 'es_ES': 'cobrados en efectivo',
                 'ca_ES': 'cobrats en efectiu'}
        orders = {l: self._member(self.env.ref(S + 'barre_ilimitado_promo'), lang=l)[1]
                  for l in LANGS}
        self._end_the_promos()
        for lang, text in words.items():
            with self.subTest(lang=lang):
                res, new = self._renew(orders[lang], lang=lang)
                self.assertIn(text, res['params']['message'])
                self.assertIn('%d' % new.invoice_ids.amount_total, res['params']['message'])
                self.assertIn(new.name, res['params']['message'])
                self.assertEqual(res['params']['type'], 'success')

    def test_the_button_says_todays_price_in_each_language(self):
        view = self.env.ref('fitness_portal.view_sale_order_form_fitness_renewal')
        for lang, text in (('en_US', "at the plan's price today"),
                           ('es_ES', 'al precio actual del plan'),
                           ('ca_ES', 'al preu actual del pla')):
            with self.subTest(lang=lang):
                self.assertIn(text, view.with_context(lang=lang).arch_db.replace('&#39;', "'"))

    def test_a_second_press_renews_nothing(self):
        _u, old = self._member(self.env.ref(S + 'barre_ilimitado_promo'))
        self._end_the_promos()
        self._renew(old)
        with self.assertRaises(UserError):
            self._renew(old)
        self.assertEqual(len(self._orders(old)), 2)

    # ── bonus classes belong to the membership they were given with ─────────

    def test_bonus_classes_stay_with_the_old_membership(self):
        unlimited = self.env.ref(S + 'barre_ilimitado_promo')
        held = (('Renew (cash)', unlimited, 200.0), ('Renew (cash)', self.retired, 145.0),
                ('Sell at the desk', unlimited, 200.0), ('Sell at the desk', self.retired, 145.0))
        held = [(route, product, price, self._member(product)[1]) for route, product, price in held]
        self._end_the_promos()
        for route, product, price, old in held:
            with self.subTest(route=route, plan=product.name):
                old.fitness_floating_credits = 4
                if route == 'Renew (cash)':
                    _res, new = self._renew(old)
                else:
                    with common.freeze_time(at(OPENS)):
                        self.env['fitness.desk.sale.wizard'].with_user(self.manager).create({
                            'partner_id': old.partner_id.id, 'plan_id': self.month.id,
                            'product_id': product._fitness_renews_as().id,
                            'payment_method': 'cash', 'amount_paid': price}).action_create_sale()
                    self.env.invalidate_all()
                    new = self._orders(old) - old
                self.assertEqual((new.start_date, old.end_date), (NEXT, NEXT - timedelta(days=1)))
                self.assertEqual(old.fitness_floating_credits, 4, 'the old bonus classes were changed')
                self.assertEqual(new.fitness_floating_credits, 0, 'bonus classes were carried over')
                self._close_job(NEXT - timedelta(days=1))
                self.assertEqual((old.fitness_floating_credits, new.fitness_floating_credits), (4, 0))
        self._close_job(NEXT)
        for route, product, _price, old in held:
            new = self._orders(old) - old
            self.assertEqual((old.subscription_state, old.fitness_floating_credits), ('6_churn', 4))
            self.assertEqual(new.fitness_floating_credits, 0)

    # ── weekly hours ────────────────────────────────────────────────────────

    def _fixed_member(self, weekday='mon'):
        events = self._classes(weekday)
        user, old = self._member(self.env.ref(S + 'barre_clase_fija_1'), price=65.0)
        self.env['fitness.clase.fija'].create({
            'subscription_id': old.id, 'calendar_event_id': events[0].id})
        self._end_the_promos()
        paid = events.filtered(
            lambda e: NEXT <= e.start.date() < NEXT + relativedelta(months=1))
        self.assertGreaterEqual(len(paid), 4, 'fixture: a month of classes')
        return user, old, paid[:4]

    def _booked(self, order):
        return self.env['fitness.booking'].search([
            ('subscription_id', '=', order.id), ('state', '=', 'booked')]).calendar_event_id

    def test_weekly_hours_are_kept_and_booked(self):
        user, old, classes = self._fixed_member()
        res, new = self._renew(old)
        self.assertEqual(new.fitness_clase_fija_ids.calendar_event_id,
                         old.fitness_clase_fija_ids.calendar_event_id)
        self.assertEqual(len(old.fitness_clase_fija_ids.filtered('active')), 1,
                         'the old hour was moved, not copied')
        self.assertFalse(new.fitness_missing_fixed_slots())
        self.assertEqual(set(self._booked(new).ids), set(classes.ids))
        self.assertEqual(res['params']['type'], 'success')
        bell = self.env['fitness.notification'].search([
            ('user_id', '=', user.id), ('notification_type', '=', 'purchase_completed')])
        self.assertEqual(bell.mapped('action_url'), ['/my/subscription'],
                         'asked to choose an hour she already has')

    def test_a_full_class_does_not_undo_the_renewal(self):
        for lang, weekday, words in (('en_US', 'mon', 'could not be booked'),
                                     ('es_ES', 'tue', 'No se han podido reservar 1 clase(s)'),
                                     ('ca_ES', 'wed', "No s'han pogut reservar 1 classe(s)")):
            with self.subTest(lang=lang):
                self._renew_with_one_full_class(lang, weekday, words)

    def _renew_with_one_full_class(self, lang, weekday, words):
        _user, old, classes = self._fixed_member(weekday)
        full = classes[1]
        full.capacity = 1
        other = self._member(self.env.ref(S + 'barre_ilimitado_promo'))[1]
        self.env['fitness.booking'].with_context(_fitness_clase_fija_placement=True).create({
            'student_id': other.partner_id.id, 'calendar_event_id': full.id,
            'subscription_id': other.id})
        self.assertGreaterEqual(full.booked_seats, full.capacity, 'fixture: the class is full')
        res, new = self._renew(old, lang=lang)
        self.assertEqual(len(new), 1)
        self.assertIn(new.invoice_ids.payment_state, ('paid', 'in_payment'))
        self.assertNotIn(full, self._booked(new))
        self.assertLessEqual(set((classes - full).ids), set(self._booked(new).ids))
        self.assertEqual(full.booked_seats, 1, 'overbooked')
        self.assertEqual((res['params']['type'], res['params']['sticky']), ('warning', True))
        self.assertIn(words, res['params']['message'])
        self.assertTrue(new.message_ids.filtered(lambda m: 'full (1/1)' in (m.body or '')),
                        'the class left out is not named on the order')

    def test_her_own_allowance_comes_with_her_hours(self):
        events, more = self._classes(), self._classes(weekday='wed')
        _u, old = self._member(self.env.ref(S + 'barre_clase_fija_1'))
        old.fitness_weekly_allowance_override = 2
        for ev in (events[0], more[0]):
            self.env['fitness.clase.fija'].create({
                'subscription_id': old.id, 'calendar_event_id': ev.id})
        self._end_the_promos()
        _res, new = self._renew(old)
        self.assertEqual(len(new.fitness_clase_fija_ids), 2)
        self.assertEqual(new.fitness_weekly_allowance_override, 2)

    # ── who is left as they were ────────────────────────────────────────────

    def test_an_unchanged_price_renews_in_place(self):
        _u, shop = self._member(self.combo)
        _u, desk = self._member(
            self.combo, price=self.combo.fitness_price_unit_for_gross(145.0))
        for old in (shop, desk):
            with self.subTest(unit=old.order_line[:1].price_unit):
                _res, new = self._renew(old)
                self.assertFalse(new, 'a second order for an unchanged plan')
                self.assertEqual(old.next_invoice_date, NEXT + relativedelta(months=1))
                self.assertFalse(old.end_date)

    def test_a_private_plan_keeps_the_price_agreed_with_her(self):
        private = self.env.ref(S + 'barre_privada_clase_fija')
        private.write({'active': True, 'sale_ok': False, 'list_price': 0.0})
        self.assertEqual(private._fitness_renews_as(), private)
        _u, old = self._member(private, price=220.0)
        _res, new = self._renew(old)
        self.assertFalse(new)
        self.assertEqual(old.next_invoice_date, NEXT + relativedelta(months=1))
        self.assertAlmostEqual(
            old.invoice_ids.sorted('id')[-1:].invoice_line_ids[:1].price_unit, 220.0)

    def test_a_free_or_never_billed_membership_is_not_repriced(self):
        plan = self.env.ref(S + 'barre_ilimitado_promo')
        _u, free = self._member(plan, price=0.0, billed=False, fitness_payment_method='free')
        free.next_invoice_date = NEXT
        _u, fresh = self._member(plan, billed=False)
        self._end_the_promos()
        self.assertFalse(free._fitness_renews_on_a_new_order())
        self.assertFalse(fresh._fitness_renews_on_a_new_order())

    def test_a_special_price_renews_at_the_normal_one(self):
        _u, old = self._member(self.combo, price=100.0)
        _res, new = self._renew(old)
        self.assertAlmostEqual(sum(new.order_line.mapped('price_unit')), 145.0)
        self.assertEqual(new.start_date, NEXT)

    # ── the retired plan ────────────────────────────────────────────────────

    def test_what_a_plan_is_renewed_on(self):
        self.assertEqual(self.retired._fitness_renews_as(), self.retired, 'on sale: itself')
        self._end_the_promos()
        self.assertEqual(self.retired._fitness_renews_as(), self.combo)
        self.assertEqual(self.combo._fitness_renews_as(), self.combo)
        self.assertIn(self.retired, self.combo._fitness_held_as())
        twin = self.combo.copy({'name': 'PP twin', 'sale_ok': True})
        self.assertEqual(self.retired._fitness_renews_as(), self.retired,
                         'two candidates: no guessing')
        self.assertNotIn(self.retired, self.combo._fitness_held_as())
        twin.active = False
        self.assertEqual(self.retired._fitness_renews_as(), self.combo)
        self.retired.weekly_class_allowance = 2
        self.assertNotEqual(self.retired._fitness_renews_as(), self.combo,
                            'other classes: another plan')

    def test_retired_plan_renews_on_the_normal_one_at_the_desk(self):
        for plan, months in ((self.month, 1), (self.quarter, 3)):
            with self.subTest(period=plan.name):
                self._set(self.retired, '1 Barre + 1 Reformer per week (Opening promo)', 130.0, True)
                user, old = self._member(self.retired, plan=plan,
                                         start=NEXT - relativedelta(months=months))
                lines = [(l.name, l.price_unit) for l in old.order_line]
                self._end_the_promos()
                _res, new = self._renew(old)
                self.assertEqual(new.fitness_subscription_product_id.product_tmpl_id, self.combo)
                self.assertAlmostEqual(sum(new.order_line.mapped('price_unit')), 145.0 * months)
                self.assertFalse([t for t in new.order_line.mapped('name') if PROMO.search(t)])
                self.assertEqual((new.start_date, old.end_date), (NEXT, NEXT - timedelta(days=1)))
                self._old_is_untouched(old, lines)
                for day in range(0, 6):
                    self._close_job(NEXT + timedelta(days=day))
                self.assertEqual(old.subscription_state, '6_churn')
                self.assertEqual(new.subscription_state, '3_progress')
                self.assertFalse(self._told_ended(user),
                                 'told her membership ended after renewing it')

    def test_sell_at_the_desk_continues_from_the_retired_plan(self):
        user, old = self._member(self.retired)
        self._end_the_promos()
        with common.freeze_time(at(OPENS)):
            wiz = self.env['fitness.desk.sale.wizard'].with_user(self.manager).create({
                'partner_id': user.partner_id.id, 'product_id': self.combo.id,
                'plan_id': self.month.id, 'payment_method': 'cash', 'amount_paid': 145.0})
            self.assertAlmostEqual(wiz.normal_price, 145.0)
            wiz.action_create_sale()
        new = self._orders(old) - old
        self.assertEqual((new.start_date, old.end_date), (NEXT, NEXT - timedelta(days=1)))
        self._close_job(NEXT)
        self.assertFalse(self._told_ended(user))

    def test_a_closed_retired_plan_comes_back_on_the_normal_one(self):
        user, old = self._member(self.retired)
        self._end_the_promos()
        self._close_job(NEXT)
        self.assertEqual(old.subscription_state, '6_churn')
        self.assertEqual(self._told_ended(user), 1, 'she did not renew: she is told, once')
        day = NEXT + timedelta(days=2)
        _res, new = self._renew(old, day=day)
        self.assertEqual(new.fitness_subscription_product_id.product_tmpl_id, self.combo)
        self.assertEqual(new.start_date, day)
        self.assertAlmostEqual(sum(new.order_line.mapped('price_unit')), 145.0, msg='a fee was added')
        self._close_job(day)
        self.assertEqual(self._told_ended(user), 1)

    def test_the_desk_list(self):
        private = self.env.ref(S + 'barre_privada_clase_fija')
        private.write({'active': True, 'sale_ok': False})
        self._end_the_promos()
        for method in ('cash', 'free'):
            with self.subTest(method=method):
                wiz = self.env['fitness.desk.sale.wizard'].with_user(self.manager).new(
                    {'payment_method': method})
                offered = self.env['product.template'].search(wiz._product_domain())
                self.assertNotIn(self.retired, offered, 'the retired promo is still sold at the desk')
                self.assertIn(self.combo, offered)
                self.assertIn(private, offered, 'a private plan left the desk')
        user = self._member(self.combo)[0]
        with common.freeze_time(at(OPENS)), self.assertRaises(UserError):
            self.env['fitness.desk.sale.wizard'].with_user(self.manager).create({
                'partner_id': user.partner_id.id, 'product_id': self.retired.id,
                'plan_id': self.month.id, 'payment_method': 'cash',
                'amount_paid': 145.0}).action_create_sale()


@tagged('post_install', '-at_install')
class TestRetiredPlanInTheApp(PlanPriceFixture, HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._fixture()
        cls.env['payment.provider'].sudo().search([]).write({'state': 'disabled'})

    def _login(self, user, lang):
        self.authenticate(user.login, PW)
        self.opener.cookies.set('mv_lang', lang)
        self.opener.cookies.set('frontend_lang', lang)

    def _renew_link(self, html):
        href = 'href="/my/packages/%d/checkout"' % self.combo.id
        return any(href in a for a in re.findall(r'<a[^>]*mv-btn-renew[^>]*>', html))

    def test_she_renews_on_the_normal_plan_in_each_language(self):
        members = {l: self._member(self.retired, lang=l) for l in LANGS}
        for _user, old in members.values():
            old.fitness_floating_credits = 4
        self._end_the_promos()
        for lang, (user, old) in members.items():
            with self.subTest(lang=lang), common.freeze_time(at(OPENS)):
                self._login(user, lang)
                shop = self.url_open('/my/packages?tab=subscriptions').text
                self.assertTrue(self._renew_link(shop), 'no Renew on the normal plan')
                self.assertNotIn('/my/packages/%d/checkout' % self.retired.id, shop)
                self.assertTrue(self._renew_link(
                    self.url_open('/my/packages/%d' % self.combo.id).text))
                # Renew on the page of the plan she holds leads to the same place.
                r = self.url_open('/my/packages/%d/checkout' % self.retired.id)
                self.assertIn('/my/packages/%d/checkout' % self.combo.id, r.url)
                self.assertIn('145.00', r.text)
                words = re.sub(r'(?s)<(script|style).*?</\1>|<[^>]+>', ' ', r.text)
                self.assertFalse(PROMO.search(words), 'the checkout says promo')
                token = re.search(r'name="csrf_token"\s+value="([^"]+)"', r.text).group(1)
                self.url_open('/my/packages/%d/checkout' % self.combo.id, data={
                    'csrf_token': token, 'plan_id': self.month.id,
                    'payment_method': 'cash', 'terms_accepted': '1'})
                new = self.env['sale.order'].search([
                    ('partner_id', '=', user.partner_id.id), ('state', '=', 'draft')])
                self.assertEqual(len(new), 1, 'no cash request was made')
                new.with_user(self.manager).action_fitness_approve_cash()
                self.env.invalidate_all()
                self.assertEqual(new.fitness_subscription_product_id.product_tmpl_id, self.combo)
                self.assertAlmostEqual(sum(new.order_line.mapped('price_unit')), 145.0)
                self.assertEqual((new.start_date, old.end_date), (NEXT, NEXT - timedelta(days=1)))
        # After the last of them: the job closes every membership that is due.
        self._close_job(NEXT)
        for lang, (user, old) in members.items():
            with self.subTest(lang=lang, after='the close job'):
                self.assertEqual(old.subscription_state, '6_churn')
                self.assertFalse(self._told_ended(user),
                                 'told her membership ended after renewing it')
                new = self._orders(old) - old
                self.assertEqual((old.fitness_floating_credits, new.fitness_floating_credits), (4, 0),
                                 'bonus classes belong to the membership they were given with')

    def test_a_repriced_plan_renewed_in_the_app_leaves_the_bonus_classes(self):
        plan = self.env.ref(S + 'barre_ilimitado_promo')
        user, old = self._member(plan)
        old.fitness_floating_credits = 2
        lines = [(l.name, l.price_unit) for l in old.order_line]
        self._end_the_promos()
        with common.freeze_time(at(OPENS)):
            self._login(user, 'en_US')
            page = self.url_open('/my/packages/%d/checkout' % plan.id).text
            token = re.search(r'name="csrf_token"\s+value="([^"]+)"', page).group(1)
            self.url_open('/my/packages/%d/checkout' % plan.id, data={
                'csrf_token': token, 'plan_id': self.month.id,
                'payment_method': 'cash', 'terms_accepted': '1'})
            new = self.env['sale.order'].search([
                ('partner_id', '=', user.partner_id.id), ('state', '=', 'draft')])
            new.with_user(self.manager).action_fitness_approve_cash()
        self.env.invalidate_all()
        self.assertAlmostEqual(sum(new.order_line.mapped('price_unit')), 200.0)
        self.assertEqual((new.start_date, old.end_date), (NEXT, NEXT - timedelta(days=1)))
        self.assertEqual((old.fitness_floating_credits, new.fitness_floating_credits), (2, 0))
        self._old_is_untouched(old, lines)

    def test_outside_the_window_the_normal_plan_is_hers_already(self):
        user, _old = self._member(self.retired)
        self._end_the_promos()
        with common.freeze_time(at(OPENS - timedelta(days=5))):
            self._login(user, 'en_US')
            for url in ('/my/packages?tab=subscriptions', '/my/packages/%d' % self.combo.id):
                self.assertNotIn('/my/packages/%d/checkout' % self.combo.id,
                                 self.url_open(url).text,
                                 '%s sells her a second membership over the first' % url)
            r = self.url_open('/my/packages/%d/checkout' % self.combo.id)
            self.assertNotIn('/checkout', r.url)

    def test_somebody_who_never_held_it(self):
        user, _old = self._member(self.env.ref(S + 'barre_ilimitado_promo'))
        self._end_the_promos()
        with common.freeze_time(at(OPENS)):
            self._login(user, 'en_US')
            r = self.url_open('/my/packages/%d/checkout' % self.retired.id)
            self.assertNotIn('/checkout', r.url, 'a plan off sale opened a checkout')
            shop = self.url_open('/my/packages?tab=subscriptions').text
            self.assertIn('/my/packages/%d/checkout' % self.combo.id, shop)
            self.assertFalse(self._renew_link(shop), 'Renew on a plan she never held')
