# -*- coding: utf-8 -*-
"""A product is offered only while it has a variant that can be sold.

Orders sell variants. A product with no options has one hidden variant,
and archiving it leaves the product itself active - so the desk, the shop
and the gift dialog, which all list products, went on offering something
no order could be made of. The desk then refused it with "has no sellable
variant", which is the right answer at the wrong moment.

What these pin, on invented products only:

  * all variants archived: gone from the desk picker, the shop and the
    gift dialog;
  * one of two variants archived: still offered everywhere;
  * the variant unarchived: offered again, with nothing to clean up;
  * a credit bought before the archive is still spent by a booking - the
    credit is the confirmed order line, not the listing;
  * a kept link to the product, its buy route or its checkout answers
    normally and creates nothing;
  * an ordinary product is offered and sold exactly as before.
"""

import re
from datetime import timedelta

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import HttpCase, tagged


@tagged("post_install", "-at_install")
class TestListingNeedsActiveVariant(HttpCase):

    longMessage = False

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["ir.config_parameter"].sudo().set_param(
            "fitness.opening_date", "")

        cls.password = "lav-student-pw-1"
        cls.student = cls.env["res.users"].with_context(
            no_reset_password=True).create({
                "name": "Lav Student",
                "login": "lav.student@example.invalid",
                "email": "lav.student@example.invalid",
                "password": cls.password,
                "lang": "en_US",
                "group_ids": [(6, 0, [
                    cls.env.ref("base.group_portal").id,
                    cls.env.ref("fitness_core.group_fitness_student").id,
                ])],
            })
        cls.partner = cls.student.partner_id
        cls.manager = cls.env["res.users"].with_context(
            no_reset_password=True).create({
                "name": "Lav Manager",
                "login": "lav.manager@example.invalid",
                "email": "lav.manager@example.invalid",
                "group_ids": [(6, 0, [
                    cls.env.ref("base.group_user").id,
                    cls.env.ref("fitness_core.group_fitness_manager").id,
                ])],
            })

        def pack(name, **extra):
            vals = {
                "name": name, "type": "service", "list_price": 70.0,
                "sale_ok": True, "fitness_is_package": True,
                "fitness_class_count": 5, "fitness_validity_days": 90,
                "fitness_class_type": "barre",
                "fitness_session_type": "group",
            }
            vals.update(extra)
            return cls.env["product.template"].create(vals)

        # One hidden variant, as every studio product has.
        cls.single = pack("Lavzq Single Variant Pack")
        # Two variants, for the "one still active" case.
        attr = cls.env["product.attribute"].create({
            "name": "Lavzq Size", "create_variant": "always",
            "value_ids": [(0, 0, {"name": "Lavzq A"}),
                          (0, 0, {"name": "Lavzq B"})],
        })
        cls.double = pack("Lavzq Two Variant Pack", attribute_line_ids=[
            (0, 0, {"attribute_id": attr.id,
                    "value_ids": [(6, 0, attr.value_ids.ids)]})])
        cls.normal = pack("Lavzq Ordinary Pack")

    def setUp(self):
        super().setUp()
        self.env.flush_all()

    # ── where a product can be offered ──────────────────────────────────────

    def _desk_offers(self, product):
        wiz = self.env["fitness.desk.sale.wizard"].with_user(self.manager).new({
            "partner_id": self.partner.id, "payment_method": "cash"})
        return product in self.env["product.template"].with_user(
            self.manager).search(wiz._product_domain())

    def _gift_offers(self, product):
        wiz = self.env["fitness.gift.wizard"].with_user(self.manager).create({
            "student_id": self.partner.id, "gift_type": "package",
            "reason": "Lavzq test reason"})
        return product in wiz.available_product_ids

    def _shop_offers(self, product):
        self.env.flush_all()
        self.authenticate(self.student.login, self.password)
        res = self.url_open("/my/packages?tab=packages", timeout=30)
        self.assertEqual(res.status_code, 200, res.text[:200])
        self.assertNotIn('name="password"', res.text, "session was lost")
        return product.name in res.text

    def _offered(self, product):
        return {"desk": self._desk_offers(product),
                "shop": self._shop_offers(product),
                "gift": self._gift_offers(product)}

    def _archive_all(self, product):
        product.product_variant_ids.write({"active": False})
        self.env.flush_all()
        self.env.invalidate_all()

    def _desk_sale(self, product):
        self.env["fitness.desk.sale.wizard"].with_user(self.manager).create({
            "partner_id": self.partner.id, "product_id": product.id,
            "payment_method": "cash", "amount_paid": 70.0,
        }).action_create_sale()
        return self.env["sale.order"].sudo().search(
            [("partner_id", "=", self.partner.id)], order="id desc", limit=1)

    # ── the tests ───────────────────────────────────────────────────────────

    def test_all_variants_archived_is_offered_nowhere(self):
        self.assertEqual(self._offered(self.single),
                         {"desk": True, "shop": True, "gift": True},
                         "the fixture product was not on offer to begin with")
        self._archive_all(self.single)
        self.assertEqual(self._offered(self.single),
                         {"desk": False, "shop": False, "gift": False},
                         "a product with no variant left was still offered")
        with self.assertRaises(UserError):
            self._desk_sale(self.single)

    def test_one_active_variant_keeps_it_offered(self):
        variants = self.double.with_context(
            active_test=False).product_variant_ids
        self.assertEqual(len(variants), 2, "the fixture needs two variants")
        variants[:1].write({"active": False})
        self.env.flush_all()
        self.env.invalidate_all()
        self.assertEqual(self._offered(self.double),
                         {"desk": True, "shop": True, "gift": True},
                         "one archived variant hid a product that can still "
                         "be sold")

    def test_unarchiving_offers_it_again(self):
        variant = self.single.product_variant_ids
        self._archive_all(self.single)
        self.assertFalse(any(self._offered(self.single).values()))
        variant.write({"active": True})
        self.env.flush_all()
        self.env.invalidate_all()
        self.assertEqual(self._offered(self.single),
                         {"desk": True, "shop": True, "gift": True},
                         "unarchiving the variant did not bring it back")

    def test_a_credit_bought_before_the_archive_is_still_spent(self):
        order = self._desk_sale(self.single)
        line = order.order_line[:1]
        self.assertEqual(order.state, "sale")
        self.assertEqual(line.fitness_remaining_classes, 5)
        self._archive_all(self.single)

        room = self.env["fitness.classroom"].create({
            "name": "Lavzq Room", "classroom_type": "barre", "capacity": 6})
        ctype = self.env["fitness.class.type"].create({
            "name": "Lavzq Barre", "classroom_type": "barre", "duration": 45,
            "level": "all", "session_type": "group",
            "classroom_id": room.id})
        start = fields.Datetime.now() + timedelta(days=3)
        event = self.env["calendar.event"].create({
            "name": "Lavzq class", "start": start,
            "stop": start + timedelta(minutes=45),
            "class_type_id": ctype.id, "is_fitness_class": True})
        booking = self.env["fitness.booking"].create({
            "student_id": self.partner.id,
            "calendar_event_id": event.id,
            "manager_override_timewindow": True,
        })
        line.invalidate_recordset()
        self.assertEqual(booking.state, "booked")
        self.assertEqual(booking.package_order_line_id, line,
                         "the booking did not draw on the credit she holds")
        self.assertEqual(line.fitness_remaining_classes, 4)

    def test_kept_links_answer_normally_and_create_nothing(self):
        self._archive_all(self.single)
        self.authenticate(self.student.login, self.password)
        # A token from a form that is still served: the ordinary product's
        # checkout. The kept link is replayed with it, as a kept tab would.
        form = self.url_open("/my/packages/%d/checkout" % self.normal.id,
                             timeout=30)
        token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', form.text)
        self.assertTrue(token, "no csrf token on the checkout page")
        token = token.group(1)
        before = self.env["sale.order"].sudo().search_count(
            [("partner_id", "=", self.partner.id)])

        pid = self.single.id
        hits = [
            ("page", self.url_open("/my/packages/%d" % pid, timeout=30)),
            ("buy", self.url_open("/my/packages/%d/buy" % pid,
                                  data={"csrf_token": token}, timeout=30)),
            ("book-free", self.url_open(
                "/my/packages/%d/book-free" % pid,
                data={"csrf_token": token}, timeout=30)),
            ("checkout", self.url_open("/my/packages/%d/checkout" % pid,
                                       timeout=30)),
            ("checkout cash", self.url_open(
                "/my/packages/%d/checkout" % pid, data={
                    "csrf_token": token, "payment_method": "cash",
                    "terms_accepted": "1"}, timeout=30)),
        ]
        for name, res in hits:
            self.assertEqual(res.status_code, 200,
                             "%s answered %s" % (name, res.status_code))
            self.assertNotIn('name="password"', res.text,
                             "%s lost the session" % name)
        self.env.invalidate_all()
        self.assertEqual(self.env["sale.order"].sudo().search_count(
            [("partner_id", "=", self.partner.id)]), before,
            "a kept link made an order for a product that cannot be sold")

        wiz = self.env["fitness.gift.wizard"].with_user(self.manager).create({
            "student_id": self.partner.id, "gift_type": "package",
            "product_id": self.single.id, "reason": "Lavzq test reason"})
        with self.assertRaises(UserError):
            wiz.action_give()

    def test_an_ordinary_product_is_offered_and_sold_as_before(self):
        self.assertEqual(self._offered(self.normal),
                         {"desk": True, "shop": True, "gift": True})
        order = self._desk_sale(self.normal)
        self.assertEqual(order.state, "sale")
        self.assertEqual(order.order_line[:1].product_id,
                         self.normal.product_variant_id)
        self.assertEqual(order.order_line[:1].fitness_remaining_classes, 5)
