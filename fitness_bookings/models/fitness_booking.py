from odoo import models, fields, api
from odoo.exceptions import ValidationError, UserError, AccessError

from odoo.addons.fitness_bookings.exceptions import LateCancellationError
from odoo.addons.fitness_core.models.studio_lang import studio_date, studio_datetime
from odoo.addons.fitness_core.models.studio_time import studio_tz

import logging
_logger = logging.getLogger(__name__)

#: How close to the start of a class a student may still cancel and keep
#: their credit, in hours. The studio can override it without a deploy by
#: setting the ``fitness.cancellation_window_hours`` system parameter.
#:
#: This was three separate hardcoded 2s, one of which decided whether the
#: credit came back. Changing the rule meant finding all three and every
#: sentence that quoted the number, and the sentences were what the portal
#: matched on to recognise the error. One value now, read in one place.
CANCELLATION_WINDOW_HOURS = 6.0

# How far ahead a student may book. The portal timetable reads this so it can
# say "booking opens on ..." in place instead of letting the student tap
# through and bounce off the ValidationError below.
BOOKING_WINDOW_DAYS = 7

# The studio does not take bookings for classes before it opens.
#
# The timetable is generated well ahead of opening, so classes exist on dates
# the studio is not running yet - the 10th and the 16th each carried a full
# day of them, and nothing stopped a student booking one. The rule had been
# agreed but was never actually written down anywhere in the code.
#
# The 16th is the opening event rather than a normal class day, so the studio
# wanted the 17th to be the first bookable day.
#
# The date lives in a system parameter and there is deliberately no default in
# code. A hard-coded 2026-09-17 here refused every booking made before that
# date in every database that ran this module - which broke the test suite the
# moment it landed, because tests create a class a few days out and book it.
# A rule that silently blocks bookings should be switched on by somebody, in
# the environment that wants it, not inherited by every new database.
#
# Set fitness.opening_date to a date to switch it on; clear it to retire the
# rule once opening has passed.
OPENING_DATE_PARAM = 'fitness.opening_date'

# How long before a class a student can no longer book it herself, in minutes.
# 0 (the default, and anything unreadable) means no limit. The studio's own
# paths - Add a student, the booking form, a walk-in, a gift, the fixed-class
# placement - are never limited: they are the studio deciding, not her.
BOOKING_CUTOFF_PARAM = 'fitness.booking_cutoff_minutes'


def fitness_opening_date(env):
    """First date the studio accepts bookings for, or None when unset."""
    raw = (env['ir.config_parameter'].sudo()
           .get_param(OPENING_DATE_PARAM) or '').strip()
    if not raw:
        return None
    try:
        return fields.Date.to_date(raw)
    except (ValueError, TypeError):
        _logger.warning(
            "[BOOKING] %s is %r, which is not a date; opening rule skipped.",
            OPENING_DATE_PARAM, raw)
        return None


class FitnessBooking(models.Model):
    _name = 'fitness.booking'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _description = 'Class Booking'
    _order = 'booking_date desc'

    # ─── Identity ─────────────────────────────────────────────────────────────

    name = fields.Char(compute='_compute_name', store=True)

    def _mail_get_partner_fields(self, introspect_fields=False):
        """Tell the mail layer that the customer on a booking is `student_id`.

        Odoo's default only looks for `partner_id` / `partner_ids`. This model
        names its customer `student_id`, so `_mail_get_partners()` found nobody,
        `_message_get_default_recipients()` returned empty, and every template
        rendered with `use_default_to=True` (the Odoo default) produced a
        mail.mail with no partner_ids and no email_to. In other words all five
        fitness notification emails were queued and could never be delivered,
        regardless of SMTP.

        Overriding this single hook is enough: it sits upstream of
        `_message_get_default_recipients`, so the base implementation keeps
        doing its own normalisation, ban-list and public-partner filtering, and
        the chatter/followers subsystem resolves the student consistently too.
        """
        fnames = super()._mail_get_partner_fields(introspect_fields=introspect_fields)
        if 'student_id' not in fnames:
            fnames = list(fnames) + ['student_id']
        return fnames

    @api.depends('student_id', 'calendar_event_id')
    def _compute_name(self):
        for rec in self:
            student = rec.student_id.name or '?'
            event = rec.calendar_event_id.name or '?'
            rec.name = f"{student} – {event}"

    # ─── Core booking fields ───────────────────────────────────────────────────

    student_id = fields.Many2one(
        'res.partner', "Student",
        required=True, ondelete='restrict', tracking=True,
    )
    calendar_event_id = fields.Many2one(
        'calendar.event', "Class",
        required=True, ondelete='restrict', tracking=True,
    )
    booking_date = fields.Datetime(
        "Booked At",
        default=lambda self: fields.Datetime.now(),
        readonly=True,
    )
    state = fields.Selection([
        ('booked',     'Booked'),
        ('attended',   'Attended'),
        ('no_show',    'No-show'),
        ('cancelled',  'Cancelled'),
    ], default='booked', tracking=True, string="Status")

    # ─── Payment source ────────────────────────────────────────────────────────

    package_order_line_id = fields.Many2one(
        'sale.order.line', "Package Credit Used",
        ondelete='set null',
        help="Which class-pack line deducted a credit for this booking.",
    )
    # Odoo 19: subscriptions are sale.order with is_subscription=True
    subscription_id = fields.Many2one(
        'sale.order', "Subscription Used",
        ondelete='set null',
        domain=[('is_subscription', '=', True)],
        help="Which subscription counted this booking against the monthly cap.",
    )

    # ─── Manager override: booking lead-time window ────────────────────────────
    # Allows a manager to book a class further ahead than booking normally
    # opens (e.g. for a student who calls in advance). Grants NO exemption
    # from any other check - capacity, weekly cap, discipline match,
    # duplicate, overlap and the cancellation window are all unaffected.
    #
    # The label said "24h" long after the window became BOOKING_WINDOW_DAYS
    # days, and it sits on the same form as the cancel buttons, so it read as
    # a cancellation override. It is read in one place only,
    # _validate_new_booking() at create(). The number in the label and the
    # help is the constant's, and a test asserts the two agree.
    #
    # field groups= hides it from the UI for non-managers.
    # Server-side: _validate_new_booking() re-checks has_group() before honouring
    # the value, so a non-manager who force-sends the field via API is still blocked.
    manager_override_timewindow = fields.Boolean(
        "Manager Override: Skip the %d-day booking window" % BOOKING_WINDOW_DAYS,
        default=False,
        groups="fitness_core.group_fitness_manager",
        help="Ticking this lets a manager book a class more than %d days "
             "ahead, which is when booking normally opens. It does NOT "
             "bypass capacity, the weekly cap, discipline match, "
             "duplicates, overlaps, or the cancellation window."
             % BOOKING_WINDOW_DAYS,
    )

    # ─── Cancellation ─────────────────────────────────────────────────────────

    cancellation_date = fields.Datetime("Cancelled At", readonly=True)
    # Why, when somebody said. Optional: the studio should be able to cancel
    # quickly, and an empty reason is honest where an invented one is not.
    cancellation_reason = fields.Text(
        "Cancelled Because", readonly=True, copy=False,
        help="What the studio said when cancelling. Shown to the student and "
             "kept on the booking.")
    # Written only by the record-an-attendance wizard. A booking created
    # after its class has happened is a different kind of record from one
    # the student made herself: it counts as attendance, never as a seat
    # booked in advance, and the roster can say so.
    fitness_recorded_after_the_fact = fields.Boolean(
        "Recorded after the class", default=False, readonly=True, copy=False,
        help="The studio recorded this attendance after the class, because "
             "she took it without booking.")
    # Set by the give-credit-back action, never by a cancellation. It
    # is what makes that action idempotent: the credit is handed back
    # once, and a second attempt is refused rather than silently
    # doubling it.
    # What the Roster and her own history show, in words. Computed
    # rather than stored so it cannot drift from the two fields it
    # describes.
    fitness_cancel_label = fields.Char(
        "Cancellation", compute='_compute_fitness_cancel_label',
        help="Whether this booking was cancelled inside the cancellation "
             "window, and whether the studio has since given the credit "
             "back.")
    # Searchable so the desk can go looking. A manager gets no
    # notification of a late cancellation - the student just stops
    # appearing - so a filter is the only way she finds them.
    fitness_is_late_cancel = fields.Boolean(
        "Cancelled late", compute='_compute_fitness_cancel_label',
        search='_search_fitness_is_late_cancel')

    # Whether cancelling THIS booking right now would forfeit the
    # credit. The confirmation sheet asks it per booking, so she is
    # warned about her own class instead of only being shown the rule.
    fitness_cancel_forfeits = fields.Boolean(
        "Cancelling now forfeits the credit",
        compute='_compute_fitness_cancel_forfeits',
        help="True while this booking is inside the cancellation window, "
             "so cancelling it now would not return the credit.")

    fitness_credit_given_back = fields.Boolean(
        "Credit given back later", default=False, readonly=True, copy=False,
        help="A manager returned the credit after this booking was "
             "cancelled inside the cancellation window.")
    fitness_credit_given_back_by = fields.Many2one(
        'res.users', "Given back by", readonly=True, copy=False)
    fitness_credit_given_back_on = fields.Datetime(
        "Given back on", readonly=True, copy=False)
    fitness_credit_given_back_reason = fields.Text(
        "Why it was given back", readonly=True, copy=False)

    credit_returned = fields.Boolean(
        "Credit Returned",
        default=False,
        help="True only when cancelled >2 h before class – credit goes back to package/subscription.",
    )

    # ─── Attendance (filled by teacher) ───────────────────────────────────────

    marked_by_id = fields.Many2one(
        'res.users', "Marked By", readonly=True,
    )
    marked_date = fields.Datetime("Marked At", readonly=True)

    # ─── Convenience related fields ────────────────────────────────────────────

    classroom_id = fields.Many2one(
        'fitness.classroom',
        related='calendar_event_id.classroom_id',
        store=True, string="Classroom",
    )
    class_type_id = fields.Many2one(
        'fitness.class.type',
        related='calendar_event_id.class_type_id',
        store=True, string="Class Type",
    )
    # calendar.event.user_id is res.users (the responsible/teacher user)
    teacher_user_id = fields.Many2one(
        'res.users',
        related='calendar_event_id.user_id',
        store=True, string="Instructor",
    )
    class_start = fields.Datetime(
        related='calendar_event_id.start',
        store=True, string="Class Start",
    )

    # ─── CREATE (all validation happens here) ─────────────────────────────────

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            self._validate_new_booking(vals)
        bookings = super().create(vals_list)
        for booking in bookings:
            booking._refresh_booked_seats()
        return bookings

    def _skip_booking_window(self, vals, student, event):
        """May this one booking ignore the seven-day window?

        False here, and overridden by the module that has a reason. The
        manager override above is a different thing: it is a field the caller
        sends and is re-checked against the group. This one is never supplied
        by the caller at all - it is worked out from the booking itself, so
        nothing a student can post will earn the exemption.
        """
        return False

    @api.constrains('student_id', 'package_order_line_id', 'subscription_id')
    def _check_credit_is_her_own(self):
        """A booking is paid with the booked student's own credit. Always.

        A manager booking by hand could name any student's pack line, and
        the class came off that student's pack: a paid class gone, nobody
        told, and the manager unable even to see whose line it was. The
        studio does not share packs, so there is no exception to allow.

        A constraint rather than a check in one caller: the booking form,
        Add a student, the desk, the gift and anything over RPC all end in
        create() or write(), and every one of them is refused here. Only
        these three fields trigger it, so existing bookings are left alone
        until somebody changes who or what pays. Read as superuser: a
        fitness manager has no Sales rights and must still be told whose
        credit it was.
        """
        for booking in self.sudo():
            student = booking.student_id
            line = booking.package_order_line_id
            if line and line.order_id.partner_id != student:
                raise ValidationError(self.env._(
                    "%(credit)s (%(order)s) belongs to %(owner)s, not to "
                    "%(student)s. A class can only be paid with the "
                    "student's own credit, so this was not saved.",
                    credit=line.product_id.name, order=line.order_id.name,
                    owner=line.order_id.partner_id.name,
                    student=student.name))
            sub = booking.subscription_id
            if sub and sub.partner_id != student:
                raise ValidationError(self.env._(
                    "Membership %(order)s belongs to %(owner)s, not to "
                    "%(student)s. A class can only be paid with the "
                    "student's own credit, so this was not saved.",
                    order=sub.name, owner=sub.partner_id.name,
                    student=student.name))

    def _validate_new_booking(self, vals):
        event = self.env['calendar.event'].browse(vals['calendar_event_id'])
        student = self.env['res.partner'].browse(vals['student_id'])

        # ── 0. A private class is booked by the studio, never by her ─────────
        #
        # The studio's rule (15 Oct): a private class is agreed with the
        # student and then booked by the studio, however she came to hold
        # the credit - a gift, a purchase in the app, or cash. Her private
        # credit covered any private class open on the timetable, so a
        # student holding one could take a class arranged for somebody else.
        #
        # Here rather than in the portal, because every way of booking ends
        # in create(): the timetable, the class page, the booking route, a
        # typed URL and a direct RPC call alike. The studio's own paths are
        # internal users (Add a student, the booking form) or run as
        # superuser (the gift, a trial approval, placement by the cron), and
        # none of them is a portal user, so none is touched.
        if (not self.env.su and self.env.user.share
                and event.exists() and event._fitness_is_private()):
            raise UserError(self.env._(
                "Private classes are arranged by the studio. The studio will "
                "contact you."))

        now = fields.Datetime.now()
        class_start = event.start
        time_until = class_start - now

        _logger.info(
            "[BOOKING] Validating: student=%s event=%s time_until=%.1f h",
            student.name, event.name, time_until.total_seconds() / 3600,
        )

        # ── 1. Class must be in the future ────────────────────────────────────
        #
        # Except when the studio is writing down what already happened. A
        # walk-in who turned up, paid cash and took the class is a fact, and
        # the roster has to be able to say so afterwards - otherwise her
        # attendance exists only in somebody's memory and her weekly
        # allowance is never consumed.
        #
        # Deliberately narrow: a context flag, and only for a manager. It is
        # not a relaxation of the rule for students, who must never be able
        # to book into the past; it is a separate act with a separate name.
        recording_history = (
            self.env.context.get('fitness_record_past_attendance')
            and (self.env.user.has_group('fitness_core.group_fitness_manager')
                 or self.env.user._is_admin()))
        if time_until.total_seconds() <= 0 and not recording_history:
            # The studio's time, not UTC, in the reader's language: these
            # refusals were f-strings, English to every student.
            local = studio_tz().fromutc(class_start.replace(tzinfo=None))
            raise ValidationError(self.env._(
                "Cannot book a class that has already started or passed "
                "(%(when)s).", when=local.strftime('%Y-%m-%d %H:%M')))

        # ── 1a. Not in the last minutes before it starts, when she books ─────
        #
        # The studio's rule (22 Oct): a student cannot book herself into a
        # class that starts within fitness.booking_cutoff_minutes. The same
        # test as the private-class block above - a portal user, not running
        # as superuser - so every way she books (timetable, class page,
        # booking route, a direct RPC call) meets it, and none of the
        # studio's paths does. Fixed-class placement is named as well: it
        # books her whole period at once and must never lose a week to this.
        if (not self.env.su and self.env.user.share
                and not self.env.context.get('_fitness_clase_fija_placement')
                and self._fitness_inside_booking_cutoff(event)):
            raise ValidationError(self.env._(
                "Online booking closes %(minutes)s minutes before the class "
                "starts.", minutes=self._booking_cutoff_minutes()))

        # ── 1b. Not before the studio opens ──────────────────────────────────
        # Checked before the 7-day window so a class on the opening day gets
        # the reason that is actually true, rather than being told to come
        # back later when coming back later would not help.
        #
        # No manager override: this is not a restriction on the student, it is
        # the studio not running classes yet, and it applies to the back office
        # for the same reason. Moving the date moves it for everyone.
        opening = fitness_opening_date(self.env)
        if opening and class_start.date() < opening:
            lang = self.env.lang
            raise ValidationError(self.env._(
                "The studio opens on %(opening)s. Classes before then are on "
                "the timetable but are not open for booking - this one is on "
                "%(day)s.",
                opening=studio_date(self.env, opening, 'd MMM y', lang),
                day=studio_datetime(self.env, class_start, 'd MMM y', lang)))

        # ── 2. Cannot book more than 7 days in advance ───────────────────────
        # Exception: a manager may tick manager_override_timewindow to bypass
        # this specific check.  The group membership is re-verified here
        # server-side so a non-manager who force-sends the field is still blocked.
        _tw_override = (
            vals.get('manager_override_timewindow')
            and (
                self.env.user.has_group('fitness_core.group_fitness_manager')
                or self.env.user.has_group('base.group_system')
            )
        )
        if (not _tw_override
                and not self._skip_booking_window(vals, student, event)
                and time_until.total_seconds() > BOOKING_WINDOW_DAYS * 86400):
            raise ValidationError(self.env._(
                "Booking opens 7 days before the class. This class starts in "
                "%(days)sd %(hours)sh - come back later.",
                days=time_until.days, hours=int(time_until.seconds / 3600)))

        _logger.info("[BOOKING] ✓ Time window OK")

        # ── 3. Concurrency-safe capacity check (row-level lock) ───────────────
        self.env.cr.execute(
            "SELECT id FROM calendar_event WHERE id = %s FOR UPDATE NOWAIT",
            [event.id],
        )
        booked = self.search_count([
            ('calendar_event_id', '=', event.id),
            ('state', 'in', ('booked', 'attended')),
        ])
        capacity = event.capacity
        if capacity and booked >= capacity:
            raise ValidationError(self.env._(
                "'%(name)s' is full - %(booked)s/%(capacity)s seats taken.",
                name=event.name, booked=booked, capacity=capacity))

        _logger.info("[BOOKING] ✓ Capacity OK (%d/%d)", booked, capacity)

        # ── 4. Prevent double-booking ─────────────────────────────────────────
        duplicate = self.search([
            ('student_id', '=', vals['student_id']),
            ('calendar_event_id', '=', vals['calendar_event_id']),
            ('state', 'in', ('booked', 'attended', 'no_show')),
        ], limit=1)
        if duplicate:
            raise ValidationError(self.env._(
                "%(student)s is already booked for this class.",
                student=student.name))

        _logger.info("[BOOKING] ✓ No duplicate")

        # ── 5. Prevent overlapping bookings (different classes, same time window) ──
        overlapping = self.search([
            ('student_id', '=', vals['student_id']),
            ('state', 'in', ('booked', 'attended')),
            ('calendar_event_id.start', '<', event.stop),
            ('calendar_event_id.stop', '>', event.start),
        ])
        if overlapping:
            raise ValidationError(self.env._(
                "%(student)s already has a booking that overlaps this class "
                "time (%(other)s).",
                student=student.name,
                other=overlapping[0].calendar_event_id.name))

        _logger.info("[BOOKING] ✓ No time overlap")

    def _notify_moved(self, origin_event):
        """Hook: the studio moved this booking to another class.

        A no-op here. fitness_notifications overrides it to tell the student -
        being moved is something that happens *to* them, so silence would mean
        turning up to a class they are no longer booked into.
        """
        return

    def unlink(self):
        """Give the seat back when a booking is deleted.

        booked_seats is not computed - it is a plain integer this model
        maintains, refreshed on create and on every state change. Deletion had
        no such hook, so a deleted booking left its seat counted forever: the
        class read 1/6 with an empty roster, and that seat could not be taken
        by anybody.

        Found on production on 2026-09-21 while looking at something else.
        Yoleyva reported a class showing one person with nobody in it; the
        phantom calendar attendee explained the header, but her class also had
        booked_seats = 1 against an empty roster, which is this. 38 classes
        were drifted.

        Cancelling remains the right way to empty a class and still is - it
        returns the credit and tells the student, where deleting silently does
        neither. This only stops a deletion leaving the count wrong.

        The events are read before the rows go, because afterwards there is
        nothing left to ask, and re-counted after, because the count has to be
        taken with the rows already gone.
        """
        events = self.mapped('calendar_event_id')
        result = super().unlink()
        for event in events:
            if not event.exists():
                continue
            count = self.search_count([
                ('calendar_event_id', '=', event.id),
                ('state', 'in', ('booked', 'attended')),
            ])
            event.sudo().booked_seats = count
            _logger.info(
                "[BOOKING] booked_seats recounted to %d for event %s after a "
                "deletion", count, event.name)
        return result

    def write(self, vals):
        """Moving a booking moves its seat, however the move was made.

        Three things can move or remove a booking and only two used to keep
        the seat counts honest: deleting one recounts through unlink, and the
        reassign wizard recounts both events itself. Typing a new class
        straight into calendar_event_id on the booking form did neither, so
        the class being left kept the seat and the class being joined never
        gained it - one edit, two wrong counters, in opposite directions.

        Found on production on 2026-09-23: Barre Groove read 1 with an empty
        roster while Barre Harmony read 1 with two students on it, both from a
        single field edit the night before. The delete fix had shipped two
        days earlier, so this was new drift rather than damage it had missed.

        Here rather than in the wizard because this is the layer every route
        passes through. The wizard now writes and lets this do the rest, so
        the student is not told twice about one move.
        """
        moving = 'calendar_event_id' in vals
        origins = {b.id: b.calendar_event_id for b in self} if moving else {}

        # A state change moves a seat too. booked_seats counts
        # ('booked','attended'), so booked -> no_show frees a seat and
        # no_show -> booked takes one back, while booked -> attended changes
        # nothing. The action methods recount for themselves, but they are
        # not the only way in: an import, an RPC call or a server action
        # writes state and used to leave the counter behind, exactly as a
        # typed calendar_event_id did before the fix above.
        #
        # Compared against the value already on the record, so a write that
        # sets state to what it already was does not trigger a pointless
        # recount.
        restating = 'state' in vals
        prior = {b.id: b.state for b in self} if restating else {}

        # Moving somebody to a class still to come clears the mark they
        # were given for the class they are leaving.
        #
        # Agostina marked Marta a no-show for 29 Sep 2026. Yoly then moved
        # her to 2 Oct. The move worked, the seat moved with it, and the
        # no-show stayed: Marta was recorded as having missed a class that
        # had not happened yet, and there was no way to take it back short
        # of editing the record. The mark described the class she was
        # pulled out of, not the one she is now in, so it does not travel.
        #
        # Only forward. A mark on a class that has already run is a record
        # of what happened in the room and is left exactly as it is - which
        # the wizard can never reach anyway, because _validate_move refuses
        # a target that has already started, but a typed calendar_event_id
        # on the booking form can.
        #
        # Skipped when the caller names a state itself: cancel-and-move
        # writes 'cancelled' in the same breath and means it.
        if moving and not restating:
            target = self.env['calendar.event'].browse(vals['calendar_event_id'])
            if target.start and target.start > fields.Datetime.now():
                stale = self.filtered(
                    lambda b: b.state in ('attended', 'no_show'))
                if stale:
                    cleared = dict(vals, state='booked',
                                   marked_by_id=False, marked_date=False)
                    # Split rather than loop: a record written twice would
                    # recount its seat twice and tell the student about one
                    # move two times over. Each booking is written once,
                    # with the vals that suit it.
                    if stale != self:
                        rest = self - stale
                        stale.write(cleared)
                        rest.write(vals)
                        return True
                    vals = cleared
                    restating = True
                    prior = {b.id: b.state for b in self}

        # The attendance rule holds on the field, not only on the buttons.
        # A write to state is what an RPC call, an import or a server
        # action does, and the buttons' checks never see it. So, for any
        # caller that is not the superuser: setting a mark needs the right
        # to mark and a class that has started; taking one off needs the
        # right to mark. Superuser code has already decided for itself.
        if restating and not self.env.su:
            target = (self.env['calendar.event'].browse(
                vals['calendar_event_id']) if moving else None)
            for booking in self:
                if vals['state'] in ('attended', 'no_show'):
                    self._check_may_mark_attendance(booking)
                    self._check_class_has_started(booking, target)
                elif (booking.state in ('attended', 'no_show')
                      and vals['state'] != booking.state):
                    self._check_may_mark_attendance(booking)

        result = super().write(vals)

        if restating:
            counted = {'booked', 'attended'}
            for booking in self:
                was, now_ = prior.get(booking.id), booking.state
                if was == now_:
                    continue
                if (was in counted) == (now_ in counted):
                    continue          # the seat did not move
                booking._refresh_booked_seats()

        if moving:
            for booking in self:
                origin = origins.get(booking.id)
                if not origin or origin == booking.calendar_event_id:
                    continue
                # The class they are in now, and the one they left.
                booking._refresh_booked_seats()
                count = self.search_count([
                    ('calendar_event_id', '=', origin.id),
                    ('state', 'in', ('booked', 'attended')),
                ])
                origin.sudo().booked_seats = count
                _logger.info(
                    "[BOOKING] moved %s from event %s to %s; left count %d",
                    booking.id, origin.id, booking.calendar_event_id.id, count)
                # They did not ask to be moved, and the class they think they
                # are attending is no longer theirs. Skipped only where the
                # caller has already said it - a cancellation, for instance.
                if not self.env.context.get('skip_fitness_notification'):
                    booking._notify_moved(origin)
        return result

    def _refresh_booked_seats(self):
        """Re-count active bookings and write back to the calendar event."""
        count = self.search_count([
            ('calendar_event_id', '=', self.calendar_event_id.id),
            ('state', 'in', ('booked', 'attended')),
        ])
        # sudo() is narrow: booked_seats is a server-computed aggregate written
        # only by the booking engine. Portal users calling action_cancel() cannot
        # write calendar.event; granting them broad event-write access would be
        # wrong. This is the only calendar.event write in the cancel path.
        self.calendar_event_id.sudo().booked_seats = count
        _logger.info(
            "[BOOKING] booked_seats updated to %d for event %s",
            count, self.calendar_event_id.name,
        )

    def action_open_reassign_wizard(self):
        """Open the cancel-or-move wizard for this one booking.

        Called from the student's booking under Students and from the class
        roster under Classes. Both arrive here so the two entry points cannot
        drift into behaving differently.
        """
        self.ensure_one()
        wizard = self.env['fitness.booking.reassign.wizard'].create({
            'booking_id': self.id,
        })
        return {
            'type': 'ir.actions.act_window',
            'name': self.env._('Cancel or move this student'),
            'res_model': 'fitness.booking.reassign.wizard',
            'res_id': wizard.id,
            'view_mode': 'form',
            'target': 'new',
        }

    # ─── CANCEL ───────────────────────────────────────────────────────────────

    @api.model
    def _booking_cutoff_minutes(self):
        """The studio's last-minute booking limit, in minutes; 0 is off."""
        raw = self.env['ir.config_parameter'].sudo().get_param(BOOKING_CUTOFF_PARAM)
        if raw in (None, False, ''):
            return 0
        try:
            return max(0, int(float(raw)))
        except (TypeError, ValueError):
            _logger.warning(
                "%s is %r, which is not a number of minutes; no booking limit "
                "applied.", BOOKING_CUTOFF_PARAM, raw)
            return 0

    @api.model
    def _fitness_inside_booking_cutoff(self, event, now=None):
        """Is `event` too close to its start for a student to book it?

        Measured in real time, UTC against UTC, so the night the clocks
        change is the same 60 minutes as any other.
        """
        cutoff = self._booking_cutoff_minutes()
        if not cutoff or not event or not event.start:
            return False
        seconds = (event.start - (now or fields.Datetime.now())).total_seconds()
        return 0 < seconds < cutoff * 60

    @staticmethod
    def _format_window(hours):
        """6.0 -> '6', 1.5 -> '1.5'. Students should not read a float."""
        return str(int(hours)) if float(hours).is_integer() else str(hours)

    @api.model
    def _cancellation_window_hours(self):
        """The studio's cancellation window, in hours.

        Reads the ``fitness.cancellation_window_hours`` system parameter and
        falls back to CANCELLATION_WINDOW_HOURS. Anything unparseable falls
        back too rather than raising: a typo in a settings field must not stop
        every cancellation in the studio.
        """
        raw = self.env['ir.config_parameter'].sudo().get_param(
            'fitness.cancellation_window_hours')
        if raw in (None, False, ''):
            return CANCELLATION_WINDOW_HOURS
        try:
            return float(raw)
        except (TypeError, ValueError):
            _logger.warning(
                "fitness.cancellation_window_hours is %r, which is not a number; "
                "falling back to %s h", raw, CANCELLATION_WINDOW_HOURS)
            return CANCELLATION_WINDOW_HOURS

    # ─── Giving a credit back after a late cancellation ───────────────────
    #
    # A student cancels inside the window and forfeits, which is the
    # policy and is now what the product does. Sometimes she then rings up
    # with a reason the studio accepts - ill, a family emergency - and the
    # studio decides to be generous. Until now there was no way to act on
    # that: the booking was cancelled, the credit was gone, and no screen
    # could return it, so the desk's only option was to hand out a free
    # class product and lose the connection to the class it was for.

    @api.depends('state', 'credit_returned', 'fitness_credit_given_back')
    def _compute_fitness_cancel_label(self):
        for booking in self:
            late = (booking.state == 'cancelled'
                    and not booking.credit_returned)
            booking.fitness_is_late_cancel = late
            if not late:
                booking.fitness_cancel_label = ''
            elif booking.fitness_credit_given_back:
                booking.fitness_cancel_label = self.env._(
                    "Cancelled late, credit given back")
            else:
                booking.fitness_cancel_label = self.env._(
                    "Cancelled late, credit kept")

    @api.depends('state', 'calendar_event_id.start')
    def _compute_fitness_cancel_forfeits(self):
        """The same comparison action_cancel makes, asked ahead of time.

        Not stored. It also depends on the clock, which no @api.depends
        can express, so a stored value would be wrong within hours of
        being written with nothing to recompute it. The two fields named
        above are the ones that CAN change it inside a transaction - the
        class being moved, the booking being cancelled - and naming them
        is what keeps the cache from going stale mid-request.
        """
        now = fields.Datetime.now()
        window = self._cancellation_window_hours()
        for booking in self:
            start = booking.calendar_event_id.start
            if booking.state != 'booked' or not start:
                booking.fitness_cancel_forfeits = False
                continue
            hours_until = (start - now).total_seconds() / 3600.0
            # The open interval at zero matches action_cancel, which
            # refuses a class that has already started rather than
            # forfeiting on it.
            booking.fitness_cancel_forfeits = 0 < hours_until <= window

    def _search_fitness_is_late_cancel(self, operator, value):
        """Cancelled, and the policy did not return the credit.

        Not expressible as a stored domain because the label is computed,
        so the search is spelled out against the two fields it reads.
        """
        if operator not in ('=', '!='):
            raise UserError(self.env._(
                "Cancelled late can only be filtered as yes or no."))
        wants = bool(value) if operator == '=' else not bool(value)
        late = [('state', '=', 'cancelled'), ('credit_returned', '=', False)]
        if wants:
            return late
        return ['!', '&'] + late

    def _restore_credit_now(self):
        """Hand one credit back to whatever paid for this booking.

        The base module knows about no credit type at all: fitness_packages
        and fitness_subscriptions each override this for theirs, exactly as
        they already override action_cancel. Deliberate - the give-back
        travels the same road as the manager's Restore Credit tick instead
        of being a second implementation that can drift from it.

        Returns True when something was actually returned.
        """
        return False

    def _check_can_give_credit_back(self):
        """Everything that must be true before a credit can be returned."""
        self.ensure_one()
        if self.state != 'cancelled':
            raise UserError(self.env._(
                "This booking is not cancelled, so there is no credit to "
                "give back."))
        if self.credit_returned:
            raise UserError(self.env._(
                "The credit for this booking was already returned when it "
                "was cancelled."))
        if self.fitness_credit_given_back:
            raise UserError(self.env._(
                "The credit for this booking has already been given back, "
                "by %(who)s on %(when)s. It is not given twice.",
                who=self.fitness_credit_given_back_by.name
                or self.env._("somebody"),
                when=self.fitness_credit_given_back_on or ''))

    def _assert_may_give_credit_back(self):
        """Manager or system, and re-checked on every entry point.

        _give_credit_back is reachable over RPC by anybody who can guess a
        method name, so the wizard's own access rule is not the guard.
        """
        if not (self.env.user.has_group('fitness_core.group_fitness_manager')
                or self.env.user.has_group('base.group_system')):
            raise AccessError(self.env._(
                "Only a studio manager can give a credit back."))

    def action_give_credit_back(self):
        """Open the dialog that asks why. The work happens on confirm."""
        self.ensure_one()
        self._assert_may_give_credit_back()
        self._check_can_give_credit_back()
        wizard = self.env['fitness.booking.credit.back.wizard'].create(
            {'booking_id': self.id})
        return {
            'type': 'ir.actions.act_window',
            'name': self.env._("Give the Credit Back"),
            'res_model': 'fitness.booking.credit.back.wizard',
            'res_id': wizard.id,
            'view_mode': 'form',
            'target': 'new',
        }

    def _give_credit_back(self, reason):
        """Return one credit, once, and write down who, when and why."""
        self.ensure_one()
        self._assert_may_give_credit_back()
        reason = (reason or '').strip()
        if not reason:
            raise UserError(self.env._(
                "Say why the credit is being given back. It is the only "
                "record anyone will have of it later."))
        self._check_can_give_credit_back()

        if not self.sudo()._restore_credit_now():
            raise UserError(self.env._(
                "Nothing could be returned: this booking has no class pack "
                "or membership recorded against it."))

        self.sudo().write({
            'fitness_credit_given_back': True,
            'fitness_credit_given_back_by': self.env.uid,
            'fitness_credit_given_back_on': fields.Datetime.now(),
            'fitness_credit_given_back_reason': reason,
        })
        # On the booking, not in a log file: in three months somebody will
        # ask why this student got a credit she was not owed.
        self.sudo().message_post(body=self.env._(
            "Credit given back by %(who)s after a late cancellation. "
            "Reason: %(reason)s",
            who=self.env.user.name, reason=reason))
        _logger.info(
            "[GIVE-CREDIT-BACK] booking %s (%s) by %s: %s",
            self.id, self.student_id.display_name, self.env.user.login,
            reason[:80])
        self._notify_credit_returned_by_studio()
        return True

    def _notify_credit_returned_by_studio(self):
        """Tell her the studio returned a credit. No-op here.

        fitness_notifications overrides it. One hook for both routes that
        return a credit against the run of the policy - Give the Credit
        Back and Cancel with reason - so she is told in the same words.
        """
        return False

    def action_cancel(self):
        """
        Cancellation rules, where W is the studio's cancellation window:
          >W h before start → credit_returned = True, student can trigger
          ≤W h before start → credit_returned = False, admin only
          admin ≤W h + not _admin_cancel_direct context → opens wizard with explicit
            restore_credit checkbox; wizard re-calls with _admin_cancel_direct=True

        W comes from _cancellation_window_hours(), never from a literal here.
        """
        window = self._cancellation_window_hours()
        # Single-record admin late-cancel: show wizard unless wizard is already calling us.
        is_admin = (
            self.env.user.has_group('base.group_system')
            or self.env.user.has_group('fitness_core.group_fitness_manager')
        )
        if (
            len(self) == 1
            and is_admin
            and not self.env.context.get('_admin_cancel_direct')
            and self.state == 'booked'
        ):
            now = fields.Datetime.now()
            hours_until = (self.calendar_event_id.start - now).total_seconds() / 3600
            if hours_until <= window:
                wizard = self.env['fitness.booking.cancel.wizard'].create({'booking_id': self.id})
                return {
                    'type': 'ir.actions.act_window',
                    'name': 'Cancel Booking (Late)',
                    'res_model': 'fitness.booking.cancel.wizard',
                    'res_id': wizard.id,
                    'view_mode': 'form',
                    'target': 'new',
                }

        for booking in self:
            if booking.state == 'cancelled':
                raise UserError(self.env._("This booking is already cancelled."))
            if booking.state in ('attended', 'no_show'):
                raise UserError(self.env._("Cannot cancel a class that has already been marked."))

            now = fields.Datetime.now()
            time_until = booking.calendar_event_id.start - now
            hours_until = time_until.total_seconds() / 3600

            _logger.info(
                "[CANCEL] %s | event=%s | %.1f h until class",
                booking.student_id.name, booking.calendar_event_id.name, hours_until,
            )

            # A student may cancel right up to the moment the class starts.
            #
            # She used to be refused inside the cancellation window, which
            # contradicted the studio's own Terms - printed in every booking
            # email and on the confirmation screen - that say a late
            # cancellation forfeits the credit. The app said she could not
            # cancel at all. So the seat stayed taken, she did not come, and
            # nobody else could have it.
            #
            # Nothing about the credit changes here. The rule below is
            # untouched: outside the window it comes back, inside it does
            # not, for a pack, an allowance and a make-up credit alike.
            # The only difference is that she is now allowed to do the
            # thing the Terms already told her the consequence of.
            #
            # The refusal that remains is the one the window check was also
            # quietly providing: a class that has already started cannot be
            # cancelled, by her. hours_until goes negative once it begins,
            # so removing the window check without this would have let a
            # student cancel last week's class.
            if hours_until <= 0 and not (
                self.env.user.has_group('base.group_system')
                or self.env.user.has_group('fitness_core.group_fitness_manager')
            ):
                # A type, not a sentence: the portal catches this class
                # rather than searching the wording for a number.
                raise LateCancellationError(
                    self.env._(
                        "%(klass)s has already started, so it can no longer "
                        "be cancelled. Speak to the studio.",
                        klass=booking.calendar_event_id.name or self.env._(
                            "This class"),
                    ),
                    window_hours=window,
                )

            # credit_returned: True when outside the window, or admin explicitly chose refund
            if hours_until > window or self.env.context.get('admin_force_refund'):
                booking.credit_returned = True
                _logger.info(
                    "[CANCEL] credit returned (%.1f h until class, force_refund=%s)",
                    hours_until, bool(self.env.context.get('admin_force_refund')),
                )
            else:
                booking.credit_returned = False
                _logger.info("[CANCEL] within %s h window - NO credit", window)

            vals = {
                'state': 'cancelled',
                'cancellation_date': fields.Datetime.now(),
            }
            # Whoever cancelled may have said why. Read from the context so
            # the reason lands in the same write as the cancellation: written
            # afterwards it would survive a cancellation that was refused.
            reason = (self.env.context.get('cancel_reason') or '').strip()
            if reason:
                vals['cancellation_reason'] = reason
            booking.write(vals)
            booking._refresh_booked_seats()
        return True

    # ─── ATTENDANCE ───────────────────────────────────────────────────────────

    def _check_may_mark_attendance(self, booking):
        """Who is allowed to say whether somebody turned up.

        The studio, or the instructor whose class it is. Not the student.

        She has write access to her own booking - that is how cancelling
        works - and the record rule scopes it to her own rows, so nothing
        stopped her calling this over RPC and marking herself attended once
        the class had started. No screen offered it, which is why it went
        unnoticed; a screen is not a permission.

        The instructor is allowed because the portal roster at
        /my/instructor is where attendance is actually taken, and that route
        has already checked the class is hers.
        """
        user = self.env.user
        if user.has_group('base.group_system') or user._is_admin():
            return
        if user.has_group('fitness_core.group_fitness_manager'):
            return
        if booking.calendar_event_id.sudo().user_id == user:
            return
        raise UserError(self.env._(
            "Only the studio or the instructor teaching this class can mark "
            "attendance."))

    def _check_class_has_started(self, booking, event=None):
        """Nobody can say whether she came to a class that has not begun.

        This used to bind the instructor only: the manager was waived, in
        the model and in the view, and a manager then marked Laia a no-show
        thirty hours before her class. A mark before the start is not a
        record of anything, whoever makes it.

        Compared on the stored UTC instant, so the boundary is the class
        start in Madrid whatever the season. From the start itself, marking
        is allowed: the instructor takes the register as the class begins.
        """
        event = event or booking.calendar_event_id
        start = event.sudo().start
        if start and fields.Datetime.now() < start:
            raise UserError(self.env._(
                "This class hasn't started yet — attendance can be marked "
                "once it begins."))

    def action_mark_attended(self):
        """Teacher marks student as attended."""
        for booking in self:
            self._check_may_mark_attendance(booking)
            self._check_class_has_started(booking)
            if booking.state != 'booked':
                raise UserError(self.env._("Only a 'Booked' entry can be marked as attended."))
            booking.write({
                'state': 'attended',
                'marked_by_id': self.env.uid,
                'marked_date': fields.Datetime.now(),
            })
            booking._refresh_booked_seats()
            _logger.info(
                "[ATTENDANCE] %s → attended (marked by %s)",
                booking.sudo().student_id.name, self.env.user.name,
            )
        return True

    def action_mark_no_show(self):
        """Teacher marks student as no-show. Credit is lost (already consumed on booking)."""
        for booking in self:
            self._check_may_mark_attendance(booking)
            self._check_class_has_started(booking)
            if booking.state != 'booked':
                raise UserError(self.env._("Only a 'Booked' entry can be marked as no-show."))
            booking.write({
                'state': 'no_show',
                'marked_by_id': self.env.uid,
                'marked_date': fields.Datetime.now(),
            })
            booking._refresh_booked_seats()
            _logger.info(
                "[NO-SHOW] %s → no-show (marked by %s)",
                booking.sudo().student_id.name, self.env.user.name,
            )
        return True

    # ─── CORRECTING A MARK ────────────────────────────────────────────────────
    #
    # A mark had no way back. Both mark actions refuse anything that is not
    # Booked, action_cancel refuses anything that IS marked, and every
    # header button hid itself - so a wrong no-show kept her credit with
    # nothing on screen able to return it. Laia's booking is in that state.
    #
    # Two corrections, each through a dialog that requires a reason and
    # writes who, when, what changed and why to the chatter:
    #
    #   * flip the mark (No-show <-> Attended). A mark NEVER changes a
    #     credit: the credit was spent when she booked, whether she came
    #     or not. Owner decision Q4 (a).
    #   * Cancel with reason, with a "Return the credit" tick, ticked by
    #     default. Only the tick returns a credit, once, of the kind the
    #     booking spent - through _restore_credit_now, the road Give the
    #     Credit Back and the Restore Credit tick already travel.
    #
    # Manager only, re-checked in the methods: they are reachable over RPC.

    fitness_class_started = fields.Boolean(
        "Class Started", compute='_compute_fitness_class_started',
        help="True from the class start time. Attendance can be marked "
             "only from then.")

    @api.depends('calendar_event_id.start')
    def _compute_fitness_class_started(self):
        now = fields.Datetime.now()
        for booking in self:
            start = booking.calendar_event_id.sudo().start
            booking.fitness_class_started = bool(start) and now >= start

    def _assert_may_correct_mark(self):
        if not (self.env.user.has_group('fitness_core.group_fitness_manager')
                or self.env.user.has_group('base.group_system')):
            raise AccessError(self.env._(
                "Only a studio manager can correct an attendance mark."))

    def _state_label(self, state):
        return dict(self._fields['state']._description_selection(
            self.env)).get(state, state)

    def _require_reason(self, reason):
        reason = (reason or '').strip()
        if not reason:
            raise UserError(self.env._(
                "Say why. It is the only record anyone will have of this "
                "change later."))
        return reason

    def _open_mark_wizard(self, kind):
        self.ensure_one()
        self._assert_may_correct_mark()
        if self.state not in ('attended', 'no_show'):
            raise UserError(self.env._(
                "Only a booking marked Attended or No-show can be corrected "
                "here."))
        wizard = self.env['fitness.booking.mark.wizard'].create({
            'booking_id': self.id, 'kind': kind})
        return {
            'type': 'ir.actions.act_window',
            'name': dict(wizard._fields['kind']._description_selection(
                self.env))[kind],
            'res_model': 'fitness.booking.mark.wizard',
            'res_id': wizard.id,
            'view_mode': 'form',
            'target': 'new',
        }

    def action_open_mark_as_attended(self):
        return self._open_mark_wizard('attended')

    def action_open_mark_as_no_show(self):
        return self._open_mark_wizard('no_show')

    def action_open_cancel_with_reason(self):
        return self._open_mark_wizard('cancel')

    def _correct_mark(self, new_state, reason):
        """Attended <-> No-show. Changes the record, never a credit."""
        self.ensure_one()
        self._assert_may_correct_mark()
        reason = self._require_reason(reason)
        if new_state not in ('attended', 'no_show'):
            raise UserError(self.env._("That is not an attendance mark."))
        if self.state not in ('attended', 'no_show'):
            raise UserError(self.env._(
                "Only a booking marked Attended or No-show can be corrected "
                "here."))
        if self.state == new_state:
            raise UserError(self.env._(
                "This booking is already marked %(state)s.",
                state=self._state_label(new_state)))
        self._check_class_has_started(self)
        old = self.state
        self.write({
            'state': new_state,
            'marked_by_id': self.env.uid,
            'marked_date': fields.Datetime.now(),
        })
        self.sudo().message_post(body=self.env._(
            "Attendance changed from %(old)s to %(new)s by %(who)s. "
            "No credit changed. Reason: %(reason)s",
            old=self._state_label(old), new=self._state_label(new_state),
            who=self.env.user.name, reason=reason))
        _logger.info("[MARK-CORRECTED] booking %s %s -> %s by %s",
                     self.id, old, new_state, self.env.user.login)
        return True

    def _cancel_marked_with_reason(self, reason, return_credit):
        """Cancel a marked booking; return its credit only when ticked."""
        self.ensure_one()
        self._assert_may_correct_mark()
        reason = self._require_reason(reason)
        # The same dialog confirmed twice (a double click, or a second tab
        # left open) reaches here with the booking already cancelled. It is
        # refused either way and the credit went back once; this only says
        # what actually happened instead of "a booked one uses Cancel or Move".
        if self.state == 'cancelled':
            raise UserError(self.env._("This booking is already cancelled."))
        if self.state not in ('attended', 'no_show'):
            raise UserError(self.env._(
                "Only a booking marked Attended or No-show is cancelled "
                "here. A booked one uses Cancel or Move."))
        old = self.state
        self.write({
            'state': 'cancelled',
            'cancellation_date': fields.Datetime.now(),
            'cancellation_reason': reason,
            'credit_returned': False,
        })
        returned = False
        if return_credit:
            # Once: the booking is cancelled now, so neither this route nor
            # a mark can reach it again, and credit_returned stops Give the
            # Credit Back from paying a second time.
            returned = self.sudo()._restore_credit_now()
            self.sudo().credit_returned = returned
            if returned:
                self._notify_credit_returned_by_studio()
        if returned:
            outcome = self.env._("Credit returned.")
        elif return_credit:
            outcome = self.env._(
                "No credit returned: nothing that can be returned paid "
                "for this booking.")
        else:
            outcome = self.env._("No credit returned.")
        self.sudo().message_post(body=self.env._(
            "Cancelled by %(who)s; it was marked %(old)s. %(outcome)s "
            "Reason: %(reason)s",
            who=self.env.user.name, old=self._state_label(old),
            outcome=outcome, reason=reason))
        _logger.info("[MARK-CANCELLED] booking %s (was %s) by %s, credit %s",
                     self.id, old, self.env.user.login,
                     'returned' if returned else 'kept')
        return True
