# -*- coding: utf-8 -*-
"""B3-1: a gift's reason reaches "Free classes given".

The report reads its Reason column from the order (fitness_free_reason).
The desk has always written it there; the gift dialog wrote the reason to
the order's chatter only, so a class, pack or membership given from the
student's form was listed with an empty Reason.

Each kind of gift is given through the wizard as a fitness manager, the
way the studio does it, and the report row is read back.
"""
from datetime import timedelta

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestGiftReasonInReport(TransactionCase):

    longMessage = False

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["ir.config_parameter"].sudo().set_param("fitness.opening_date", "")
        Users = cls.env["res.users"].with_context(no_reset_password=True)
        cls.manager = Users.create({
            "name": "Reason Manager", "login": "reason.manager@example.invalid",
            "group_ids": [(6, 0, [cls.env.ref("base.group_user").id,
                                  cls.env.ref("fitness_core.group_fitness_manager").id])],
        })
        cls.student = Users.create({
            "name": "Reason Student", "login": "reason.student@example.invalid",
            "email": "reason.student@example.invalid",
            "group_ids": [(6, 0, [cls.env.ref("base.group_portal").id,
                                  cls.env.ref("fitness_core.group_fitness_student").id])],
        })
        cls.ctype = cls.env["fitness.class.type"].create({
            "name": "Reason Barre", "classroom_type": "barre", "duration": 45,
            "level": "all", "session_type": "group",
        })
        cls.pack = cls.env["product.template"].create({
            "name": "Reason Pack 5", "list_price": 70.0, "type": "service",
            "sale_ok": True, "fitness_is_package": True,
            "fitness_class_count": 5, "fitness_validity_days": 90,
            "fitness_class_type": "barre", "fitness_session_type": "group",
        })
        cls.membership = cls.env["product.template"].create({
            "name": "Reason Membership", "list_price": 95.0, "type": "service",
            "sale_ok": True, "fitness_is_subscription_plan": True,
            "recurring_invoice": True, "fitness_class_type": "barre",
            "fitness_session_type": "group", "weekly_class_allowance": 2,
        })
        cls.plan = cls.env.ref("sale_subscription.subscription_plan_month")

    def _give(self, reason, **vals):
        vals.update({"student_id": self.student.partner_id.id, "reason": reason})
        self.env["fitness.gift.wizard"].with_user(self.manager).create(vals).action_give()
        self.env.flush_all()
        self.env.invalidate_all()

    def _reason_listed(self, reason):
        rows = self.env["fitness.free.credit.report"].sudo().search([
            ("student_id", "=", self.student.partner_id.id)])
        return rows.filtered(lambda r: r.reason == reason)

    def test_a_given_class_lists_its_reason(self):
        start = fields.Datetime.now() + timedelta(days=3)
        event = self.env["calendar.event"].create({
            "name": "Reason class", "start": start,
            "stop": start + timedelta(minutes=45), "class_type_id": self.ctype.id,
            "is_fitness_class": True, "capacity": 7,
        })
        self._give("Birthday, agreed with Yoleyva", gift_type="class",
                   calendar_event_id=event.id)
        self.assertTrue(self._reason_listed("Birthday, agreed with Yoleyva"),
                        "a class given from the gift dialog is listed without its reason")

    def test_a_given_pack_lists_its_reason(self):
        self._give("Brought three friends", gift_type="package",
                   product_id=self.pack.id)
        self.assertTrue(self._reason_listed("Brought three friends"),
                        "a pack given from the gift dialog is listed without its reason")

    def test_a_given_membership_lists_its_reason(self):
        self._give("Instagram competition winner", gift_type="membership",
                   product_id=self.membership.id, plan_id=self.plan.id)
        self.assertTrue(self._reason_listed("Instagram competition winner"),
                        "a membership given from the gift dialog is listed without its reason")
