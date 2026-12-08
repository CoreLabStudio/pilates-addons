import base64
import binascii
import json
import logging
from datetime import timedelta, datetime as _dt_cls, date as _date_cls
from dateutil.relativedelta import relativedelta as _relativedelta
from itertools import groupby as _groupby
from urllib.parse import quote, urlencode


_logger = logging.getLogger(__name__)


def _madrid_month(when):
    """The 'YYYY-MM' a stored time falls in, on the studio's calendar.

    Stored datetimes are naive UTC: the first two hours of a Madrid month
    are still the previous month in UTC, so a class at 00:30 on the 1st was
    filed under the month before. Plain dates are already calendar dates.
    """
    if isinstance(when, _dt_cls):
        when = studio_tz().fromutc(when.replace(tzinfo=None))
    return when.strftime('%Y-%m')

import pytz

try:
    from babel.dates import (
        format_date as _babel_format_date,
        format_datetime as _babel_format_datetime,
    )
    _BABEL_OK = True
except Exception:
    _BABEL_OK = False

from odoo import http, fields
from odoo.tools import float_is_zero
from odoo.exceptions import UserError, ValidationError
from odoo.addons.fitness_subscriptions.models.membership_dates import FEE_WINDOW_DAYS
from odoo.addons.fitness_bookings.exceptions import LateCancellationError
from odoo.http import request

# The booking rule itself lives on the model; importing it keeps the
# timetable's "booking opens ..." notice honest if the studio changes it.
from odoo.addons.fitness_bookings.models.fitness_booking import (
    BOOKING_WINDOW_DAYS, fitness_opening_date)
from odoo.addons.fitness_core import class_colors
from odoo.addons.fitness_core.models.studio_lang import (
    recipient_lang, studio_date, studio_datetime, studio_lang)
from odoo.addons.fitness_core.models.studio_time import (
    studio_midnight_utc, studio_today, studio_tz)

try:
    from odoo.addons.payment.controllers.portal import PaymentPortal as _OdooPaymentPortal
    _PAYMENT_OK = True
except Exception:
    _OdooPaymentPortal = http.Controller
    _PAYMENT_OK = False

# The studio is in Madrid and its classes happen there. Every class time
# the portal prints is on this clock, whoever is reading it.
STUDIO_TZ = 'Europe/Madrid'

STUDENT_GROUP = 'fitness_core.group_fitness_student'
TEACHER_GROUP = 'fitness_core.group_fitness_teacher'
LOOK_AHEAD_DAYS = 14
# The Available list opens on the month.
#
# It used to default to a week, and a week is often empty: the studio does not
# run classes every day, and around opening there were none at all in the next
# seven. A student landing on a blank page concludes the studio has no classes
# rather than that this particular week is quiet, and nothing on the page
# corrects them. A month is nearly always populated, and Today and This week
# are one tap away for anyone who wants them.
DEFAULT_LOOK_AHEAD_DAYS = 30
# Today / this week / this month. "This month" is a rolling 30 days rather
# than to the end of the calendar month: the window is expressed in days
# everywhere below, and a calendar month would give a student on the 29th a
# two-day "month". A link still holding the old days=14 falls back to the
# default week rather than 404ing.
RANGE_CHOICES = (1, 7, 30)

# Mirror of constants in fitness_subscriptions.models.sale_order

# Placeholder payment details. The studio replaces these from
# Settings → Technical → System Parameters without touching code.
PAYMENT_PARAM_DEFAULTS = {
    'fitness_portal.bizum_phone': '+34 600 000 000',
    'fitness_portal.bank_iban': 'ES00 0000 0000 0000 0000 0000',
    'fitness_portal.bank_holder': 'CoreLab Studio',
}

PAYMENT_METHODS = ('bizum', 'transfer')



class FitnessStudentPortal(http.Controller):

    # ── /my/account redirect ─────────────────────────────────
    # Odoo's standard account-details page is unstyled in our custom
    # portal. Send it to the Profile Hub which handles all account info.
    @http.route('/my/account', type='http', auth='user', website=True, sitemap=False)
    def account_redirect(self, **kw):
        return request.redirect('/my')

    # ══════════════════════════════════════════════════════════
    #  ABOUT CORELAB  (/my/about)
    # ══════════════════════════════════════════════════════════

    @http.route('/my/about', type='http', auth='user', website=True, sitemap=False)
    def portal_about(self, **kw):
        is_teacher = request.env.user.has_group(TEACHER_GROUP)
        return request.render('fitness_portal.portal_about_corelab', {
            'is_teacher': is_teacher,
        })

    # ══════════════════════════════════════════════════════════
    #  HOME  (post-login landing page, bottom-nav tab 1)
    # ══════════════════════════════════════════════════════════

    @http.route('/my/home', type='http', auth='user', website=True, sitemap=False)
    def portal_home(self, **kw):
        if request.env.user.has_group(TEACHER_GROUP):
            return request.redirect('/my/instructor/classes')
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        _ = request.env._
        partner = request.env.user.partner_id
        now = fields.Datetime.now()

        upcoming = request.env['fitness.booking'].search([
            ('student_id', '=', partner.id),
            ('state', '=', 'booked'),
            ('class_start', '>', now),
        ], order='class_start asc')

        has_any_bookings = bool(request.env['fitness.booking'].search_count([
            ('student_id', '=', partner.id),
        ]))

        full_name = partner.name or ''
        student_name = full_name.split()[0] if full_name else full_name

        if has_any_bookings:
            welcome = (_('Welcome back, %s') % student_name) if student_name else _('Welcome back')
        else:
            welcome = (_('Welcome, %s') % student_name) if student_name else _('Welcome')

        n = len(upcoming)
        if n == 0:
            schedule_hint = _('Nothing booked yet')
        elif n == 1:
            schedule_hint = _('%d class booked') % n
        else:
            schedule_hint = _('%d classes booked') % n

        news_posts = request.env['fitness.news.post'].search(
            [], order='sequence asc, publish_date desc, id desc', limit=3
        )

        # The hero's trial button points at the news post carrying a call to
        # action - the trial announcement. These posts are created as data and
        # have no xmlid, so there is nothing stable to ref(); "the post with a
        # CTA" is the marker. None found means no button, rather than a button
        # that goes somewhere arbitrary.
        _trial_post = request.env['fitness.news.post'].search(
            [('cta_url', '!=', False)], order='sequence asc, id asc', limit=1
        )
        # Gated on the same rule as trial_offer_url below. This is the second,
        # quieter trial CTA and it was gated on nothing at all - so a student
        # who had already asked saw "Book a Free Trial" sitting directly above
        # the line telling her the request was with the studio - one inviting
        # her to ask, the other saying she already had. It opens the trial news
        # post rather than the form, so it is a contradiction rather than a
        # second way in, but it is the contradiction 68e5314 set out to remove
        # and it closed only the loud offer. Found by looking at the rendered
        # page, which is the only place the two appear together.
        _trial_open = (self._trial_offer_open()
                       and not self._trial_entitlement_used(partner)
                       and not self._pending_trial_request(partner))
        trial_post_url = (('/my/news/%d?back=/my/home' % _trial_post.id)
                          if (_trial_post and _trial_open) else False)

        credit_pools = self._trial_pool_appended(partner, self._credit_pools(partner.id))

        # Prompts for shop categories the student owns nothing in. Independent
        # of Next up, which is about booking with what you already have; this is
        # about not owning anything in the first place. Each tile links to the
        # tab that sells that category.
        missing = partner._fitness_missing_purchases()
        # Owns nothing in any category: the hero's "Book a Class" would drop
        # them into an empty calendar, so it points at the shop instead.
        has_no_purchases = all(missing.values())
        purchase_prompts = [p for p in (
            {'key': 'membership', 'show': missing['membership'],
             'label': _('Membership'), 'status': _('No active membership'),
             'cta': _('View plans'), 'href': '/my/packages?tab=subscriptions'},
            {'key': 'package', 'show': missing['package'],
             'label': _('Class packages'), 'status': _('Discover our packages'),
             'cta': _('Buy'), 'href': '/my/packages?tab=packages'},
            {'key': 'class', 'show': missing['class'],
             'label': _('Initiation Class'), 'status': _('No active class'),
             'cta': _('View initiation class'), 'href': '/my/packages?tab=classes'},
        ) if p['show']]
        # Membership and packages sit side by side; the class tile spans
        # the row underneath. Split here rather than in QWeb so the
        # template stays free of list comprehensions.
        prompt_pair = [p for p in purchase_prompts if p['key'] != 'class']
        prompt_wide = [p for p in purchase_prompts if p['key'] == 'class']
        # A membership that reserves a weekly class books nothing until the
        # day is chosen. She is asked at checkout, but an app closed before
        # answering must not lose the question - so Home keeps it in front of
        # her until it is answered, rather than leaving her paying for an
        # empty schedule with nothing on screen explaining why.
        needs_fixed_slot = bool(self._clase_fija_subs_needing_slots(partner))

        return request.render('fitness_portal.portal_student_home', {
            'welcome':          welcome,
            'student_name':     student_name,
            'needs_fixed_slot': needs_fixed_slot,
            'lbl_slot_title':   _('Choose your weekly class'),
            'lbl_slot_body':    _(
                'Your membership reserves the same class every week. Tell us '
                'which one and we will book it for you from now on.'),
            'lbl_slot_cta':     _('Choose my day'),
            'upcoming_count':   n,
            'next_booking':     upcoming[:1],
            'schedule_hint':    schedule_hint,
            'primary_credit':   credit_pools[0] if credit_pools else None,
            'credit_pools':     credit_pools,
            'purchase_prompts': purchase_prompts,
            'prompt_pair':      prompt_pair,
            'prompt_wide':      prompt_wide,
            'has_any_bookings': has_any_bookings,
            'has_no_purchases': has_no_purchases,
            'lbl_choose_plan':  _('Start by choosing your plan.'),
            'lbl_explore_shop': _('Explore packages, memberships & initiation classes'),
            'news_posts':       news_posts,
            'trial_post_url':   trial_post_url,
            'lbl_book_trial':   _('Book a Free Trial'),
            # Offered only while there is one to take. Once it is spent the
            # prompt would be an invitation to something they cannot have.
            #
            # /my/trial is the app's way in to the same request form the public
            # site uses. It no longer books anything: the old page browsed
            # classes and booked one outright, which cannot work alongside a
            # three-student minimum, so the wording says request rather than
            # book.
            # Hidden once she has asked, as well as once she has taken it.
            # The entitlement check answers whether the trial was TAKEN, and a
            # request still sitting with the studio has no order behind it, so
            # it answered False - Home went on offering a free trial to
            # somebody who had already asked for one, and the form opened.
            # The shop grid and the product page already said "Request sent";
            # this card never asked.
            'trial_offer_url':  ('/my/trial'
                                 if (self._trial_offer_open()
                                     and not self._trial_entitlement_used(partner)
                                     and not self._pending_trial_request(partner))
                                 else False),
            'trial_pending':    bool(self._pending_trial_request(partner)),
            'lbl_trial_pending': _('Your trial request is with the studio'),
            'lbl_trial_offer':  _('Request your free trial class'),
            'lbl_lets_book':    _("Let's book your first class."),
            'lbl_timetable':      _('Weekly Timetable'),
            # The notification card. Permission can only ever be granted by
            # the person on their own device - no server, and no admin, can
            # turn this on for somebody else - so asking well is the whole of
            # the feature from here.
            'lbl_notif_title':   _('Turn on notifications'),
            'lbl_notif_sub':     _('Get told when a class is cancelled, moved, '
                                   'or your booking is confirmed.'),
            'lbl_notif_cta':     _('Turn on'),
            'lbl_notif_dismiss': _('Not now'),
            'lbl_notif_close':   _('Close'),
            'lbl_push_on':       _('Notifications are on for this device.'),
            'lbl_push_blocked':  _('Your phone is blocking notifications for this app. '
                                   'Turn them on in your phone settings for CoreLab, '
                                   'then reload this page.'),
            'lbl_push_dismissed': _('No answer given yet - tap again and choose Allow.'),
            'lbl_push_failed':   _('Could not register this device for notifications.'),
            # An iPhone in Safari cannot take notifications at all - not
            # "badly", not "after a prompt": the browser has no PushManager
            # outside an installed app, so there is no button we could draw
            # that would do anything. It used to be shown nothing whatsoever,
            # which is the worst of both: no notifications and no way to find
            # out why. The three steps below are the ones already written for
            # the install prompt, reused rather than reworded, so a student
            # who meets both cards reads the same instructions twice.
            'lbl_notif_ios_title': _('Turn on notifications'),
            'lbl_notif_ios_sub':   _('On iPhone, notifications work once CoreLab '
                                     'is on your Home Screen. It takes three taps:'),
            # Blocked is a decision the browser will not let the page revisit,
            # so this card deliberately carries no button: only the phone's
            # own settings can undo it.
            'lbl_notif_blocked_title': _('Notifications are turned off'),
            'lbl_notif_blocked_sub':   _('You may miss a cancellation or a change '
                                         'of time. To turn them back on:'),
            'lbl_notif_blocked_ios':   _('iPhone: Settings, then CoreLab, '
                                         'then Notifications, then Allow.'),
            'lbl_notif_blocked_android': _('Android: press and hold the CoreLab '
                                           'icon, tap App info, then '
                                           'Notifications.'),
            'lbl_install_title':   _('Install CoreLab'),
            'lbl_install_sub':     _('Add it to your home screen for one-tap booking.'),
            'lbl_install_cta':     _('Install'),
            'lbl_install_dismiss': _('Not now'),
            'lbl_ios_title':       _('Add CoreLab to your Home Screen'),
            'lbl_ios_step1':       _('Tap the Share button at the bottom of Safari.'),
            'lbl_ios_step2':       _('Scroll down and tap "Add to Home Screen".'),
            'lbl_ios_step3':       _('Tap "Add" in the top right corner.'),
            # Not a step list. Only iOS gets numbered instructions, because
            # only iOS has no way to install from the page at all. Any other
            # browser that did not offer a prompt gets one sentence pointing
            # at its own menu - there is no button we could give it that
            # would work.
            'lbl_gen_note':        _('Your browser installs apps from its own menu: '
                                     'look for "Install app" or "Add to Home screen".'),
            'lbl_ios_foot':        _('CoreLab will then open like any other app, without the browser bars.'),
            'lbl_timetable_desc': _('Every class we run, week by week'),
            'lbl_timetable_cta':  _('View timetable'),
        })

    def _recent_payment_tx(self, partner):
        """The payment she has just made: her latest transaction of the last
        30 minutes, or an empty recordset."""
        Tx = request.env['payment.transaction'].sudo()
        if not partner:
            return Tx
        window = fields.Datetime.now() - timedelta(minutes=30)
        return Tx.search(
            [('partner_id', '=', partner.id),
             ('create_date', '>=', fields.Datetime.to_string(window))],
            order='create_date desc', limit=1)

    def _recent_payment_paid_for(self, partner, orders):
        """Did the payment she has just made pay one of these orders?

        Compared by the contract each order descends from, so paying the
        renewal of a membership counts as paying that membership, whichever
        of the two is the one still owed its hours.
        """
        paid = self._recent_payment_tx(partner).sale_order_ids
        if not paid or not orders:
            return False

        def contract(so):
            return so.origin_order_id or so
        return bool(paid.mapped(contract) & orders.mapped(contract))

    def _recent_payment_state(self, partner):
        """done, pending or failed, for a student just back from paying.

        done ONLY when the money arrived AND the order was confirmed, which
        is what actually puts the credit in her account. Production shows
        why the two are separate questions: S00414 sat with a done
        transaction against an unconfirmed order because Stripe's
        notification never reached Odoo, and had to be settled by hand.
        Telling her "payment received" at that moment would have been a
        promise the account could not keep.

        pending covers draft, pending and authorized:

          draft       the transaction was started and Odoo has not heard
                      back. NOT harmless - S00389 is a live order with two
                      draft transactions and Stripe saying the money was
                      taken. So draft is "we are checking", never "nothing
                      happened".
          pending     the provider has it and has not settled. Bizum sits
                      here while the bank app is open.
          authorized  Stripe's manual-capture state: the amount is reserved
                      on her card and nothing has been taken. Only Stripe
                      offers it here, and only when capture_manually is set;
                      Bizum does not. The studio has to capture it, so from
                      her side it is still in progress.

        failed is only cancel and error - a provider saying outright that it
        did not happen.
        """
        tx = self._recent_payment_tx(partner)
        if not tx:
            return None
        if tx.state in ('cancel', 'error'):
            return 'failed'
        if tx.state == 'done' and tx.sale_order_ids and all(
                o.state in ('sale', 'done') for o in tx.sale_order_ids):
            return 'done'
        # Everything else - draft, pending, authorized, and done against an
        # order that has not confirmed - is still in progress. Erring this
        # way keeps a promise we can keep instead of a confirmation we
        # cannot.
        return 'pending'

    @staticmethod
    def _booking_closed_label():
        """The sentence that stands where Book would, inside the last-minute limit."""
        minutes = request.env['fitness.booking'].sudo()._booking_cutoff_minutes()
        return request.env._(
            "Online booking closes %(minutes)s minutes before the class starts.",
            minutes=minutes)

    def _recent_purchase_is_private(self, partner):
        """Was what she has just paid for a private class, and nothing else?"""
        tx = self._recent_payment_tx(partner)
        lines = tx.sale_order_ids.order_line.filtered(
            lambda l: l.product_id.fitness_is_package)
        return bool(lines) and all(
            l.product_id.fitness_session_type == 'private' for l in lines)

    def _notif_labels(self):
        """Every string the opt-in card, dialog and key-moment ask need.

        One builder rather than a fourth copy. The same labels are already
        spelled out in three contexts - Home, Studio and Notifications - and
        a fourth would be a fourth place to forget when the wording changes.
        Anything new asks for them here.
        """
        _ = request.env._
        return {
            'lbl_notif_title':   _('Turn on notifications'),
            'lbl_notif_sub':     _('Get told when a class is cancelled, moved, '
                                   'or your booking is confirmed.'),
            'lbl_notif_cta':     _('Turn on'),
            'lbl_notif_dismiss': _('Not now'),
            'lbl_notif_close':   _('Close'),
            'lbl_push_on':       _('Notifications are on for this device.'),
            'lbl_push_blocked':  _('Your phone is blocking notifications for '
                                   'this app. Turn them on in your phone '
                                   'settings for CoreLab, then reload this page.'),
            'lbl_push_dismissed': _('No answer given yet - tap again and '
                                    'choose Allow.'),
            'lbl_push_failed':   _('Could not register this device for '
                                   'notifications.'),
            'lbl_ios_step1':     _('Tap the Share button at the bottom of Safari.'),
            'lbl_ios_step2':     _('Scroll down and tap "Add to Home Screen".'),
            'lbl_ios_step3':     _('Tap "Add" in the top right corner.'),
        }

    def _cancel_forfeit_label(self):
        """What she is told when THIS cancellation would forfeit.

        The policy sentence beside it states the rule in general; this one
        states the consequence for the class in front of her, which is the
        difference between a notice and a warning. Same source for the
        number, so the two can never disagree.
        """
        Booking = request.env['fitness.booking'].sudo()
        hours = Booking._format_window(Booking._cancellation_window_hours())
        return request.env._(
            "This class starts in less than %(hours)s hours. If you cancel "
            "now you will not get your credit back.",
            hours=hours,
        )

    def _fee_window_label(self):
        """The 30-day renewal rule, in her language, beside the registration card.

        Neither number is typed: the days are FEE_WINDOW_DAYS, the one the
        fee rule and the Renewals list read, and the amount is
        _registration_fee_amount(), the one the registration line above it
        reads - so a studio that changes either changes this sentence too,
        and the card cannot quote two prices. With no active registration
        product there is no fee to warn about, and nothing is shown.
        """
        fee = self._registration_fee_amount()
        if not fee:
            return ''
        return request.env._(
            "Your membership ends on its last paid day. You have %(days)s days "
            "to renew without paying the registration fee again. After that, "
            "the %(fee)s registration fee applies.",
            days=FEE_WINDOW_DAYS, fee=fee)

    def _cancel_policy_label(self):
        """The studio's cancellation rule, in her language, with the real N.

        Section 4 of the Terms, shortened to its two load-bearing sentences,
        so the screen and the confirmation email say the same thing as the
        legal text rather than a third version of it.

        The number is never written down here. It comes from
        fitness.cancellation_window_hours through the booking model's own
        helper, so a studio that changes the setting changes this sentence
        too - and _format_window keeps 6.0 from reaching a student as "6.0".
        """
        Booking = request.env['fitness.booking'].sudo()
        hours = Booking._format_window(Booking._cancellation_window_hours())
        return request.env._(
            "You must cancel at least %(hours)s hours before the class "
            "starts to recover your credit. Cancellations made less than "
            "%(hours)s hours before the class, or no-shows, will result in "
            "full credit deduction with no refund.",
            hours=hours,
        )

    # ══════════════════════════════════════════════════════════
    #  STUDIO  (bottom-nav tab 2 — "Available" | "My Schedule")
    # ══════════════════════════════════════════════════════════

    @http.route('/my/studio', type='http', auth='user', website=True, sitemap=False)
    def studio(self, view=None, booked=None, cancelled=None, credit_returned=None,
               error=None, days=None, discipline=None, trial=None, **kw):
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        _ = request.env._
        partner = request.env.user.partner_id
        active_view = 'schedule' if view == 'schedule' else 'available'

        values = {
            'active_view':     active_view,
            # Which room's tab opens. Set when a student has just taken a
            # trial, so they land on the discipline they chose rather than
            # having to find it among both.
            'active_discipline': (discipline
                                  if discipline in ('barre', 'reformer')
                                  else False),
            # Shown while the credit is unspent, however they got here.
            'just_took_trial':  bool(self._unused_trial_credit(partner)),
            'lbl_trial_next':   request.env._(
                'Your free trial class is waiting - pick any class below and '
                'book it. Booking opens a week before each class.'),
            'booked':          bool(booked),
            'lbl_cancel_policy': self._cancel_policy_label(),
            'lbl_cancel_forfeit': self._cancel_forfeit_label(),
            'cancelled':       bool(cancelled),
            'credit_returned': bool(credit_returned),
            'error_msg':       error or None,
            'primary_credit':  self._primary_credit(partner.id),
            # The offer that follows a confirmed booking. Asked here because
            # this is the one moment the student has just told us she cares
            # when this class happens - which is exactly what a notification
            # is for. The card itself is revealed by the browser under the
            # same rules and the same counter as the one on Home.
            'lbl_notif_booked_title': _('Want a reminder before this class?'),
            'lbl_notif_booked_sub':   _("We'll tell you if the time changes "
                                        'or the class is cancelled.'),
            'lbl_notif_cta':          _('Turn on'),
            'lbl_notif_dismiss':      _('Not now'),
            'lbl_push_on':            _('Notifications are on for this device.'),
            'lbl_push_blocked':       _('Your phone is blocking notifications for '
                                        'this app. Turn them on in your phone '
                                        'settings for CoreLab, then reload this page.'),
            'lbl_push_dismissed':     _('No answer given yet - tap again and '
                                        'choose Allow.'),
            'lbl_push_failed':        _('Could not register this device for '
                                        'notifications.'),
        }
        full_name = partner.name or ''
        values['student_name'] = full_name.split()[0] if full_name else full_name

        values['timeframe_labels'] = {
            'week':  _('This week'),
            'today': _('Today'),
            'month': _('This month'),
        }

        if active_view == 'schedule':
            values.update(self._schedule_values(partner))
        else:
            values.update(self._available_values(partner, days))

        # The date filter groups classes by day: the studio's day, not
        # UTC's, or a class at 00:30 Madrid sits under the day before.
        values['madrid_date'] = (
            lambda dt: studio_tz().fromutc(dt.replace(tzinfo=None)).strftime(
                '%Y-%m-%d') if dt else '')
        return request.render('fitness_portal.portal_student_studio', values)

    def _calendar_labels(self, _):
        """Strings the shared calendar needs - defined once on the model."""
        return request.env['fitness.calendar.grid'].labels(
            _, [d[:3] for d in self._weekday_labels()], request.env.lang)

    @staticmethod
    def _discipline_tabs(types, _):
        """The two-room toggle, or nothing.

        Only Reformer and Barre are rooms a student picks between - 'any' and
        blank are class types that belong to neither, and they stay visible
        under whichever tab is showing rather than being filtered away into
        somewhere with no tab.

        Returned empty unless BOTH rooms are actually present: a toggle whose
        other side is always empty is worse than no toggle, and the studio runs
        weeks where only one room has classes a given student can book.
        """
        rooms = [t for t in ('reformer', 'barre') if t in types]
        if len(rooms) < 2:
            return []
        labels = {'reformer': _('Reformer'), 'barre': _('Barre')}
        return [{'key': t, 'label': labels[t]} for t in rooms]

    def _available_values(self, partner, days=None):
        """Day-grouped list of bookable classes (the 'Available' view).

        The window defaults to a week. Loading the full fourteen days put
        every class in the DOM at once, which on a phone meant a page tens
        of thousands of pixels tall before the student saw anything useful.
        """
        _ = request.env._
        lang = request.env.lang or studio_lang(request.env)
        now = fields.Datetime.now()

        try:
            sel_days = int(days)
        except (TypeError, ValueError):
            sel_days = DEFAULT_LOOK_AHEAD_DAYS
        if sel_days not in RANGE_CHOICES:
            sel_days = DEFAULT_LOOK_AHEAD_DAYS
        window_end = now + timedelta(days=sel_days)

        eligible_types = self._eligible_class_types(partner.id)

        non_rebookable_ids = set(
            request.env['fitness.booking'].search([
                ('student_id', '=', partner.id),
                ('state', 'in', ('booked', 'no_show')),
                ('class_start', '>', now),
            ]).mapped('calendar_event_id.id')
        )

        # Classes before the studio opens stay listed. Filtering them out
        # emptied this page: the default window is seven days, and on 9 Sept
        # every class inside it fell before opening, so the student saw a
        # blank page and concluded there were no classes at all. They are
        # shown as not-yet-bookable instead, which is what the page already
        # does for the seven-day booking window.
        all_events = request.env['calendar.event'].sudo().search([
            ('is_fitness_class', '=', True),
            ('class_state', '!=', 'cancelled'),
            ('start', '>', now),
            ('start', '<', window_end),
        ], order='start asc')

        # The studio's rule: this is the timetable everyone sees, and it
        # shows no private classes. A private class is arranged with one
        # student, and once the studio books her it is in her My Schedule.
        events = all_events.filtered(
            lambda e: (
                e.id not in non_rebookable_ids
                and self._has_seats(e)
                and self._discipline_matches(e, eligible_types)
                and not e._fitness_is_private()
            )
        )

        user_tz = self._user_tz()
        today_local = pytz.UTC.localize(now).astimezone(user_tz).date()
        tomorrow_local = today_local + timedelta(days=1)

        # Pre-load type and category image flags in one batch read to avoid
        # the QWeb safe_eval restriction that blocks binary field lazy-loads.
        class_types = events.mapped('class_type_id').sudo()
        ct_image_map = {}
        cat_of_ct = {}
        if class_types:
            for row in class_types.read(['id', 'image_1920', 'category_id']):
                ct_image_map[row['id']] = bool(row['image_1920'])
                cat_of_ct[row['id']] = row['category_id'][0] if row['category_id'] else False
        categories = class_types.mapped('category_id').sudo()
        cat_image_map = {}
        if categories:
            for row in categories.read(['id', 'image_1920']):
                cat_image_map[row['id']] = bool(row['image_1920'])

        Booking = request.env['fitness.booking'].sudo()
        grouped_events = []
        _current_date = None
        _current_items = []
        for ev in events:
            local_dt = pytz.UTC.localize(ev.start).astimezone(user_tz)
            ev_date = local_dt.date()
            if ev_date != _current_date:
                if _current_items:
                    grouped_events.append((
                        _current_date,
                        _day_label(_current_date, today_local, tomorrow_local, _, lang),
                        _current_items,
                    ))
                _current_date = ev_date
                _current_items = []
            seats_v = (ev.capacity - ev.booked_seats) if ev.capacity else None
            if seats_v is not None and 1 <= seats_v <= 2:
                seats_label = (_('%d spot left') % seats_v) if seats_v == 1 else (_('%d spots left') % seats_v)
            else:
                seats_label = None
            ct_id = ev.class_type_id.id if ev.class_type_id else False
            cat_id = cat_of_ct.get(ct_id, False)
            _current_items.append({
                'event':        ev,
                # Inside the studio's last-minute limit: the card says so
                # instead of offering Book.
                'closed':       Booking._fitness_inside_booking_cutoff(ev, now),
                'local_time':   local_dt.strftime('%H:%M'),
                'seats_v':      seats_v,
                'seats_label':  seats_label,
                'type_has_img': ct_image_map.get(ct_id, False),
                'cat_id':       cat_id,
                'cat_has_img':  cat_image_map.get(cat_id, False),
            })
        if _current_items:
            grouped_events.append((
                _current_date,
                _day_label(_current_date, today_local, tomorrow_local, _, lang),
                _current_items,
            ))

        n = len(events)
        if grouped_events:
            subtitle = (_('%d class available') % n) if n == 1 else (_('%d classes available') % n)
        else:
            subtitle = _('Ready to book a class?')

        # The two-room toggle replaces the old All/Reformer/Barre chip row:
        # one control per question, and it matches the toggle the timetable and
        # the shop already use.
        ct_types = {(ev.class_type_id.classroom_type or '') for ev in events if ev.class_type_id}
        discipline_tabs = self._discipline_tabs(ct_types, _)

        cal_days, cal_meta = request.env['fitness.calendar.grid'].build(
            events, user_tz, today_local,
            dow_labels=[d[:3] for d in self._weekday_labels()])

        return {
            'events':          events,
            'grouped_events':  grouped_events,
            'has_sources':     bool(eligible_types),
            'look_ahead_days': sel_days,
            'sel_days':        sel_days,
            'range_chips':     [
                {'days': 1,  'label': _('Today')},
                {'days': 7,  'label': _('This week')},
                {'days': 30, 'label': _('This month')},
            ],
            'today_local':     today_local,
            'subtitle':        subtitle,
            'empty_state':     _('No classes available in the next %d days for your plan. Check back soon!') % sel_days,
            **self._no_sources_prompt(partner),
            'discipline_tabs': discipline_tabs,
            'lbl_booking_closed': self._booking_closed_label(),
            # Same grid the timetable and My Schedule use, given this page's
            # own set of classes: what this student may actually book.
            'calendar_days': cal_days,
            'calendar_meta': cal_meta,
            **self._calendar_labels(_),
        }

    def _schedule_values(self, partner):
        """Day-grouped list of the student's upcoming bookings ('My Schedule')."""
        _ = request.env._
        # Same signal the Classes view uses (see _classes_values), deliberately:
        # _fitness_missing_purchases() answers "owns a category", which stays true
        # for a single class already spent, so My Schedule invited a student with
        # nothing left to book to go and book. _eligible_class_types() answers
        # "can book something right now" - it counts running memberships and only
        # unexpired package lines with credits remaining.
        has_sources = bool(self._eligible_class_types(partner.id))
        lang = request.env.lang or studio_lang(request.env)
        now = fields.Datetime.now()

        # No look-ahead cap. This used to stop at 28 days, which meant a class
        # the studio had confirmed could sit outside the student's own view of
        # their schedule - approving a trial into a slot five weeks out left
        # the student with a booking they could not see anywhere. Any number
        # chosen here would have the same failure the first time somebody books
        # further ahead than it, so the window is gone rather than widened:
        # every confirmed future booking is listed.
        bookings = request.env['fitness.booking'].search([
            ('student_id', '=', partner.id),
            ('state', '=', 'booked'),
            ('class_start', '>', now),
        ], order='class_start asc')

        user_tz = self._user_tz()
        today_local = pytz.UTC.localize(now).astimezone(user_tz).date()
        tomorrow_local = today_local + timedelta(days=1)

        grouped = []
        current_date = None
        current_group = []
        for booking in bookings:
            local_dt = pytz.UTC.localize(booking.class_start).astimezone(user_tz)
            local_date = local_dt.date()
            if local_date != current_date:
                if current_date is not None:
                    grouped.append((current_date, _day_label(current_date, today_local, tomorrow_local, _, lang), current_group))
                current_date = local_date
                current_group = []
            current_group.append(booking)
        if current_date is not None:
            grouped.append((current_date, _day_label(current_date, today_local, tomorrow_local, _, lang), current_group))

        bk_types = {(b.class_type_id.classroom_type or '') for b in bookings if b.class_type_id}
        discipline_tabs = self._discipline_tabs(bk_types, _)

        # Only this student's own classes, and every one of them is booked by
        # definition, so the grid marks them all as such.
        own_events = bookings.mapped('calendar_event_id')
        cal_days, cal_meta = request.env['fitness.calendar.grid'].build(
            own_events, user_tz, today_local, booked_event_ids=set(own_events.ids),
            dow_labels=[d[:3] for d in self._weekday_labels()])

        return {
            'grouped_bookings':  grouped,
            'has_sources':       has_sources,
            **self._no_sources_prompt(partner),
            'subtitle':          _('Upcoming classes'),
            'schedule_empty':    _('No upcoming classes.'),
            'discipline_tabs':   discipline_tabs,
            'calendar_days':     cal_days,
            'calendar_meta':     cal_meta,
            **self._calendar_labels(_),
        }

    # Legacy routes — kept so old bookmarks, emails and browser history
    # continue to land on the right place instead of 404-ing.
    @http.route('/my/classes', type='http', auth='user', website=True, sitemap=False)
    def available_classes(self, **kw):
        qs = urlencode({k: v for k, v in kw.items() if v})
        return request.redirect('/my/studio' + (('?' + qs) if qs else ''))

    @http.route('/my/schedule', type='http', auth='user', website=True, sitemap=False)
    def my_schedule(self, **kw):
        return request.redirect('/my/studio?view=schedule')

    # ══════════════════════════════════════════════════════════
    #  CLASS DETAIL + BOOK / CANCEL
    # ══════════════════════════════════════════════════════════

    @http.route('/my/classes/<int:event_id>', type='http', auth='user',
                website=True, sitemap=False, methods=['GET'])
    def class_detail(self, event_id, **kw):
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        partner = request.env.user.partner_id
        now = fields.Datetime.now()

        event = request.env['calendar.event'].sudo().browse(event_id)
        if not event.exists() or not event.is_fitness_class:
            return request.redirect('/my/studio')

        # Check if student already has a live booking for this event
        existing = request.env['fitness.booking'].search([
            ('student_id', '=', partner.id),
            ('calendar_event_id', '=', event_id),
            ('state', 'in', ('booked', 'no_show')),
        ], limit=1)

        eligible_types = self._eligible_class_types(partner.id)
        discipline_ok = self._discipline_matches(event, eligible_types)
        seats_left = max(0, event.capacity - event.booked_seats) if event.capacity else None

        # The booking window is decided here rather than left to the booking
        # route. That route can only answer by redirecting to /my/studio with
        # the error in the query string, which threw the student off the page
        # they were reading. Checking first means the page can simply say when
        # booking opens, and never offer a button that cannot work.
        # Seven days before the class, and nothing else. Taking the later of
        # this and the studio's opening date looked sensible and was not: a
        # class on the 17th then advertised "booking opens 17 Sep", the same
        # day it runs. The opening date decides which classes may be booked at
        # all, not when booking opens for the ones that qualify - a class on or
        # after opening follows the ordinary rule, so the 17th opens on the
        # 10th exactly as every other class does.
        opens_at = event.start - timedelta(days=BOOKING_WINDOW_DAYS)
        # A first trial booking is exempt. The window exists to stop students
        # hoarding slots months ahead with credits they renew monthly; someone
        # claiming a single free trial is not that, and telling them to come
        # back in six weeks is how a first visit gets abandoned. Decided here
        # as well as in the model: the model would refuse the booking, but the
        # page would never have offered the button in the first place.
        in_window = opens_at <= now or self._trial_booking_exempt(partner, event)

        is_private = event._fitness_is_private()
        # The studio's last-minute limit, said on the page rather than met as
        # an error after she taps. Same test the model applies.
        closed = request.env['fitness.booking'].sudo()._fitness_inside_booking_cutoff(event, now)
        can_book = (
            not existing
            and not is_private
            and not closed
            and bool(eligible_types)
            and discipline_ok
            and in_window
            and (seats_left is None or seats_left > 0)
            and event.start > now
        )

        # Exactly one state drives the call to action. Ordered by what the
        # student can actually act on: no point saying "booking opens Tuesday"
        # to someone who has nothing to book it with, or offering either to
        # someone looking at a class that is already full.
        if existing:
            book_state = 'booked'
        elif event.start <= now:
            book_state = 'past'
        elif is_private:
            # Arranged by the studio: no button, whatever she holds.
            book_state = 'private'
        elif closed:
            book_state = 'closed'
        elif seats_left == 0:
            book_state = 'full'
        elif not eligible_types and self._trial_request_open(partner):
            # Nothing to book with, but their free class is still theirs to
            # ask for. Deep links and back buttons reach this page directly,
            # so it answers for itself rather than relying on the list.
            book_state = 'trial_request'
        elif not (eligible_types and discipline_ok):
            book_state = 'buy'
        elif not in_window:
            book_state = 'not_open'
        else:
            book_state = 'book'

        shop_href = '/my/packages?%s' % urlencode({
            'tab': 'classes',
            'discipline': event.class_type_id.classroom_type or 'reformer',
        })

        user_tz = self._user_tz()
        local_start = pytz.UTC.localize(event.start).astimezone(user_tz)
        local_stop = pytz.UTC.localize(event.stop).astimezone(user_tz)

        _ = request.env._
        lang = request.env.lang or studio_lang(request.env)

        if _BABEL_OK:
            try:
                local_date_label = _babel_format_date(
                    local_start.date(), format='EEEE, d MMMM', locale=lang,
                ).capitalize()
            except Exception:
                local_date_label = local_start.strftime('%A, %d %B')
        else:
            local_date_label = local_start.strftime('%A, %d %B')

        minutes = int(round((event.stop - event.start).total_seconds() / 60)) if event.stop else 0
        if minutes >= 60 and minutes % 60 == 0:
            hours = minutes // 60
            duration_label = _('%d h') % hours
        elif minutes > 60:
            duration_label = _('%(h)d h %(m)d min') % {'h': minutes // 60, 'm': minutes % 60}
        elif minutes:
            duration_label = _('%d min') % minutes
        else:
            duration_label = None

        if seats_left is None:
            seats_status_label = None
        elif seats_left == 0:
            seats_status_label = _('Class is full')
        elif seats_left == 1:
            seats_status_label = _('Only %d spot left') % seats_left
        elif seats_left <= 2:
            seats_status_label = _('Only %d spots left') % seats_left
        else:
            seats_status_label = _('%d spots available') % seats_left

        full_name = partner.name or ''
        student_name = full_name.split()[0] if full_name else full_name

        # Pre-load image flags for the 4-tier fallback (binary fields not accessible via QWeb safe_eval)
        ct = event.class_type_id.sudo()
        type_has_img = False
        cat_id = False
        cat_has_img = False
        if ct:
            ct_row = ct.read(['id', 'image_1920', 'category_id'])[0]
            type_has_img = bool(ct_row.get('image_1920'))
            cat_ref = ct_row.get('category_id')
            if cat_ref:
                cat_id = cat_ref[0]
                cat_row = ct.env['fitness.class.category'].sudo().browse(cat_id).read(['image_1920'])[0]
                cat_has_img = bool(cat_row.get('image_1920'))

        return request.render('fitness_portal.portal_student_class_detail', {
            'event':               event,
            'can_book':            can_book,
            'book_state':          book_state,
            'shop_href':           shop_href,
            **self._no_sources_prompt(partner),
            'opens_on': (
                self._short_date(pytz.UTC.localize(opens_at).astimezone(user_tz))
                if book_state == 'not_open' else None
            ),
            'already_booked':      bool(existing),
            # The id, not just the boolean: the detail page can now cancel,
            # and /my/classes/<id>/cancel is keyed on the booking.
            'existing_booking':    existing,
            'seats_left':          seats_left,
            'seats_status_label':  seats_status_label,
            'duration_label':      duration_label,
            'lbl_private_by_studio': _('Private classes are arranged by the studio. '
                                       'The studio will contact you.'),
            'lbl_booking_closed':  self._booking_closed_label(),
            'lbl_description':     _('Description'),
            'lbl_duration':        _('Duration'),
            'lbl_instructor':      _('Instructor'),
            'lbl_room':            _('Room'),
            'lbl_studio_note':     _('Note from the studio'),
            # Said on the class she is deciding to book rather than once at
            # signup, because that is the only moment it is actionable. The
            # studio was repeating it by message every time somebody turned
            # up without socks.
            'lbl_what_to_bring':   _('What to bring'),
            'lbl_bring_items':     _('Bring a towel, grip socks and water.'),
            'local_start':         local_start,
            'local_stop':          local_stop,
            'local_date_label':    local_date_label,
            'primary_credit':      self._primary_credit(partner.id),
            'student_name':        student_name,
            'booked':              bool(kw.get('booked')),
            'lbl_cancel_policy':   self._cancel_policy_label(),
            'lbl_cancel_forfeit':  self._cancel_forfeit_label(),
            **self._notif_labels(),
            'error_msg':           kw.get('error') or None,
            'type_has_img':        type_has_img,
            'cat_id':              cat_id,
            'cat_has_img':         cat_has_img,
        })

    @http.route('/my/classes/<int:event_id>/book', type='http',
                auth='user', website=True, sitemap=False, methods=['POST'])
    def book_class(self, event_id, **kw):
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        partner = request.env.user.partner_id
        event = request.env['calendar.event'].sudo().browse(event_id)
        if not event.exists() or not event.is_fitness_class:
            qs = urlencode({'error': request.env._('Class not found.')})
            return request.redirect(f'/my/studio?{qs}')
        if event.class_state == 'cancelled':
            qs = urlencode({'error': request.env._(
                'This class has been cancelled and can no longer be booked.')})
            return request.redirect(f'/my/studio?{qs}')

        # A trial is never claimed here. This route used to mint a confirmed
        # zero-priced order the moment somebody pressed Book, which is how the
        # entitlement got spent without the studio seeing a request. The page
        # no longer offers the button, and this is the same answer for a stale
        # tab or a hand-made POST: the form, not a booking.
        if self._trial_request_open(partner):
            return request.redirect('/my/trial')

        # A trial credit the student is already holding still goes first.
        # Nothing is claimed here any more, so this only ever names a credit
        # that exists - minted by approval, or bought from the shop back when
        # it sold them that way - and only for a class the credit covers.
        trial_credit = self._unused_trial_credit(partner)
        trial_line = (trial_credit.id
                      if trial_credit and self._trial_booking_exempt(partner, event)
                      else False)

        try:
            vals = {
                'student_id': partner.id,
                'calendar_event_id': event_id,
            }
            # Naming the line is what makes the free trial go first. Left to
            # choose for itself, the picker sorts by expiry and would happily
            # spend a paid credit that expires sooner, quietly charging a
            # student for the class their free trial was meant to cover.
            if trial_line:
                vals['package_order_line_id'] = trial_line
            request.env['fitness.booking'].create(vals)
        except (UserError, ValidationError) as exc:
            qs = urlencode({'error': str(exc)})
            return request.redirect(f'/my/studio?{qs}')

        return request.redirect('/my/studio?booked=1')

    @http.route('/my/classes/<int:booking_id>/cancel', type='http',
                auth='user', website=True, sitemap=False, methods=['POST'])
    def cancel_booking(self, booking_id, next=None, **kw):
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        _ = request.env._
        partner = request.env.user.partner_id
        booking = request.env['fitness.booking'].browse(booking_id)

        # Cancel buttons live on both Studio views; come back to the one used.
        base = '/my/studio?view=schedule' if next == 'schedule' else '/my/studio?'
        base = base if base.endswith('?') else base + '&'

        if not booking.exists() or booking.student_id != partner:
            qs = urlencode({'error': _('Booking not found or does not belong to your account.')})
            return request.redirect(f'{base}{qs}')

        try:
            booking.action_cancel()
        except LateCancellationError as exc:
            # Caught by type. This used to search the model's English error text
            # for "less than 2 hours", so changing either the wording or the
            # number silently dropped the student back to a raw model message.
            #
            # The only refusal left is a class that has already started - a
            # late cancel is allowed and forfeits the credit. This page then
            # told her the class "starts in less than 6 hours", which was
            # untrue, and in English whatever she reads. The model's own
            # message says what happened, in her language.
            qs = urlencode({'error': exc.args[0] if exc.args else str(exc)})
            return request.redirect(f'{base}{qs}')
        except (UserError, ValidationError) as exc:
            qs = urlencode({'error': str(exc)})
            return request.redirect(f'{base}{qs}')

        if booking.credit_returned:
            return request.redirect(f'{base}cancelled=1&credit_returned=1')
        return request.redirect(f'{base}cancelled=1')

    # ══════════════════════════════════════════════════════════
    #  HISTORY  (sub-page of Profile → My Classes)
    # ══════════════════════════════════════════════════════════

    @http.route('/my/history', type='http', auth='user', website=True, sitemap=False)
    def my_history(self, period=None, **kw):
        import re as _re
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        partner = request.env.user.partner_id
        now = fields.Datetime.now()
        today = studio_today()
        lang_code = (request.lang.code if request.lang else None) or studio_lang(request.env)

        cutoff_start = cutoff_end = None
        if period and _re.match(r'^\d{4}-\d{2}$', period):
            try:
                yr, mo = int(period[:4]), int(period[5:7])
                # Madrid midnights, as UTC: the studio's month.
                cutoff_start = studio_midnight_utc(_date_cls(yr, mo, 1))
                cutoff_end = studio_midnight_utc(_date_cls(
                    yr + (1 if mo == 12 else 0), 1 if mo == 12 else mo + 1, 1))
            except ValueError:
                period = 'all'
        else:
            period = 'all'

        booking_domain = [
            ('student_id', '=', partner.id),
            '|',
            ('class_start', '<', now),
            ('state', 'in', ['no_show', 'cancelled']),
        ]
        if cutoff_start:
            booking_domain.append(('class_start', '>=', cutoff_start))
        if cutoff_end:
            booking_domain.append(('class_start', '<', cutoff_end))

        # Build available months from all bookings (no cutoff) for the picker
        all_month_keys = sorted({
            _madrid_month(b.class_start)
            for b in request.env['fitness.booking'].search([
                ('student_id', '=', partner.id),
                ('class_start', '!=', False),
            ], order='class_start desc', limit=500)
            if b.class_start
        }, reverse=True)
        available_months = []
        for mk in all_month_keys:
            try:
                dt = _dt_cls.strptime(mk + '-01', '%Y-%m-%d')
                lbl = _babel_format_date(dt, format='MMMM yyyy', locale=lang_code) if _BABEL_OK else mk
            except Exception:
                lbl = mk
            available_months.append({'key': mk, 'label': lbl})

        past_bookings = request.env['fitness.booking'].search(
            booking_domain, order='class_start desc', limit=200)

        orders = request.env['sale.order'].search([
            ('partner_id', '=', partner.id),
            ('state', '=', 'sale'),
            '|',
            ('is_subscription', '=', True),
            ('fitness_is_package', '=', True),
        ], order='date_order desc')

        subscriptions = orders.filtered(lambda o: o.is_subscription)

        packs = []
        for order in orders.filtered(lambda o: o.fitness_is_package):
            pack_line = order.order_line.filtered(
                lambda l: l.fitness_original_class_count > 0
            )[:1]
            if pack_line:
                validity_end = pack_line.fitness_validity_end_date
                is_expired = (
                    (validity_end and validity_end < today)
                    or pack_line.fitness_remaining_classes <= 0
                )
                if is_expired:
                    continue
                packs.append({
                    'order':      order,
                    'line':       pack_line,
                    'is_expired': is_expired,
                })

        _ = request.env._
        full_name = partner.name or ''
        student_name = full_name.split()[0] if full_name else full_name

        month_groups = []
        for month_key, items in _groupby(
            past_bookings,
            key=lambda b: _madrid_month(b.class_start) if b.class_start else 'unknown'
        ):
            entries = list(items)
            try:
                dt = _dt_cls.strptime(month_key + '-01', '%Y-%m-%d')
                label = _babel_format_date(dt, format='MMMM yyyy', locale=lang_code) if _BABEL_OK else month_key
            except Exception:
                label = month_key
            month_groups.append({'key': month_key, 'label': label, 'entries': entries})

        # A gift is never billed: its card says when it ends - her last paid
        # day, in the app's own "Valid until" - instead of "Next billing".
        free_ends = {}
        for sub in subscriptions:
            if sub.sudo()._fitness_is_free_membership():
                last = sub.sudo()._fitness_paid_up_to()
                if last:
                    free_ends[sub.id] = studio_date(
                        request.env, last, 'd MMM y',
                        request.env.lang or studio_lang(request.env))
        return request.render('fitness_portal.portal_student_history', {
            'free_ends':         free_ends,
            'lbl_filter_period': _('Filter period'),
            'month_groups':      month_groups,
            'subscriptions':     subscriptions,
            'packs':             packs,
            'primary_credit':    self._primary_credit(partner.id),
            'student_name':      student_name,
            'filter_period':     period,
            'available_months':  available_months,
            'lbl_enrolled':      _('Enrolled'),
            'lbl_next_billing':  _('Next billing'),
            'lbl_bonus_credits': _('Bonus credits'),
            'lbl_purchased':     _('Purchased'),
            'lbl_remaining':     _('Remaining'),
            'lbl_valid_until':   _('Valid until'),
        })

    # ══════════════════════════════════════════════════════════
    #  CREDIT HISTORY  (ledger — every credit-affecting event)
    # ══════════════════════════════════════════════════════════

    @http.route('/my/credits', type='http', auth='user', website=True, sitemap=False)
    def credit_history(self, period=None, **kw):
        import re as _re
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        _ = request.env._
        partner = request.env.user.partner_id
        lang_code = (request.lang.code if request.lang else None) or studio_lang(request.env)
        all_entries = self._credit_ledger(partner)

        # Validate and apply period filter
        if period and _re.match(r'^\d{4}-\d{2}$', period):
            filtered = [e for e in all_entries
                        if e.get('when') and hasattr(e['when'], 'strftime')
                        and _madrid_month(e['when']) == period]
        else:
            period = 'all'
            filtered = all_entries

        # Build month picker from full (unfiltered) history
        months_seen = {}
        for e in all_entries:
            when = e.get('when')
            if when and hasattr(when, 'strftime'):
                mk = _madrid_month(when)
                if mk not in months_seen:
                    try:
                        dt = _dt_cls.strptime(mk + '-01', '%Y-%m-%d')
                        lbl = _babel_format_date(dt, format='MMMM yyyy', locale=lang_code) if _BABEL_OK else mk
                    except Exception:
                        lbl = mk
                    months_seen[mk] = lbl
        available_months = [{'key': k, 'label': v}
                            for k, v in sorted(months_seen.items(), reverse=True)]

        # Group filtered entries by month for display
        mg_dict = {}
        for e in filtered:
            when = e.get('when')
            if when and hasattr(when, 'strftime'):
                mk = _madrid_month(when)
                if mk not in mg_dict:
                    try:
                        dt = _dt_cls.strptime(mk + '-01', '%Y-%m-%d')
                        lbl = _babel_format_date(dt, format='MMMM yyyy', locale=lang_code) if _BABEL_OK else mk
                    except Exception:
                        lbl = mk
                    mg_dict[mk] = {'label': lbl, 'key': mk, 'entries': []}
                mg_dict[mk]['entries'].append(e)
        month_groups = [v for _, v in sorted(mg_dict.items(), reverse=True)]

        # Localise each entry's timestamp into the user's timezone + locale
        user_tz = self._user_tz()
        for e in all_entries:
            raw = e.get('when')
            if raw and hasattr(raw, 'tzinfo'):
                try:
                    if raw.tzinfo is None:
                        aware = pytz.utc.localize(raw)
                    else:
                        aware = raw
                    local_dt = aware.astimezone(user_tz)
                    if _BABEL_OK:
                        e['when_str'] = _babel_format_datetime(
                            local_dt,
                            format='d MMM yyyy · HH:mm',
                            locale=lang_code,
                        )
                    else:
                        e['when_str'] = local_dt.strftime('%d %b %Y · %H:%M')
                except Exception:
                    e['when_str'] = str(raw)
            else:
                e['when_str'] = str(raw) if raw else ''

        full_name = partner.name or ''
        student_name = full_name.split()[0] if full_name else full_name

        return request.render('fitness_portal.portal_credit_history', {
            'lbl_filter_period': _('Filter period'),
            'entries':            filtered,
            'month_groups':       month_groups,
            'available_months':   available_months,
            'filter_period':      period,
            'current_total':      all_entries[0]['balance'] if all_entries else self._credit_total(partner),
            'primary_credit':     self._primary_credit(partner.id),
            'student_name':       student_name,
            'ledger_empty':       _('No credit activity yet. Buy a package to get started.'),
            'label_credits_page': _('Balance'),
            'label_credits_sub':  _('All changes to your credits'),
        })

    def _credit_total(self, partner):
        """Credits the student can book with right now. See res.partner."""
        return partner.sudo()._fitness_credit_total()

    def _credit_ledger(self, partner):
        """Chronological ledger of every event that moved the credit count.

        Sources are the models that already record the movements — no new
        bookkeeping model is introduced:
          * sale.order.line (class packs)  → purchase, expiry
          * sale.order       (subscriptions) → promo floating credits
          * fitness.booking                → spend, refund, no-show

        The running balance is anchored on the live credit total and walked
        backwards, so the newest row always shows the real current balance
        even when a student's records predate this page.
        """
        _ = request.env._
        today = studio_today()
        events = []

        # ── Class-pack purchases and expiries ────────────────────────
        pack_lines = request.env['sale.order.line'].sudo().search([
            ('order_partner_id', '=', partner.id),
            ('product_id.fitness_is_package', '=', True),
            ('fitness_original_class_count', '>', 0),
        ])
        for line in pack_lines:
            order = line.order_id
            when = order.date_order or fields.Datetime.now()
            events.append({
                'when':  when,
                'delta': line.fitness_original_class_count,
                'kind':  'purchase',
                'title': line.product_id.name or _('Class pack'),
                'meta':  _('Package purchased · %s') % (order.name or ''),
            })
            vend = line.fitness_validity_end_date
            if vend and vend < today and line.fitness_remaining_classes > 0:
                events.append({
                    'when':  _dt_cls.combine(vend, _dt_cls.min.time()),
                    'delta': -line.fitness_remaining_classes,
                    'kind':  'expiry',
                    'title': line.product_id.name or _('Class pack'),
                    'meta':  _('Credits expired'),
                })

        # ── Subscription started + promo bonus (separate lines) ──────
        subs = request.env['sale.order'].sudo().search([
            ('partner_id', '=', partner.id),
            ('fitness_subscription_product_id', '!=', False),
        ])
        for sub in subs:
            product = sub.fitness_subscription_product_id
            bonus = product.fitness_promo_first_cycle_bonus or 0
            # The opening offer is now a discount on the five base plans rather
            # than a free extra class, so there is no window-based bonus to
            # synthesise here any more - only what the product itself grants.
            effective_bonus = bonus

            # Subscription started (always neutral, no delta)
            events.append({
                'when':  sub.date_order or fields.Datetime.now(),
                'delta': 0,
                'kind':  'neutral',
                'title': product.name or _('Subscription'),
                'meta':  _('Subscription started · %s') % (sub.name or ''),
            })
            # Opening promo bonus — shown as a distinct credit line
            if effective_bonus:
                events.append({
                    'when':  sub.date_order or fields.Datetime.now(),
                    'delta': effective_bonus,
                    'kind':  'purchase',
                    'title': _('Opening promo bonus'),
                    'meta':  _('+%d class') % effective_bonus,
                })

        # ── Bookings, cancellations and no-shows ─────────────────────
        bookings = request.env['fitness.booking'].search([
            ('student_id', '=', partner.id),
        ])
        for booking in bookings:
            name = booking.calendar_event_id.name or _('Class')
            paid_with_credit = bool(
                booking.package_order_line_id or booking.fitness_used_floating_credit
            )
            if booking.state == 'cancelled':
                if booking.credit_returned:
                    events.append({
                        'when':  booking.cancellation_date or booking.booking_date,
                        'delta': 1,
                        'kind':  'refund',
                        'title': name,
                        'meta':  _('Booking cancelled · credit returned'),
                    })
                else:
                    events.append({
                        'when':  booking.cancellation_date or booking.booking_date,
                        'delta': 0,
                        'kind':  'neutral',
                        'title': name,
                        'meta':  _('Booking cancelled · no credit returned'),
                    })
                # The original spend still happened — record it too.
                if paid_with_credit:
                    events.append({
                        'when':  booking.booking_date,
                        'delta': -1,
                        'kind':  'spend',
                        'title': name,
                        'meta':  _('Class booked'),
                    })
            elif booking.state == 'no_show':
                events.append({
                    'when':  booking.class_start or booking.booking_date,
                    'delta': 0,
                    'kind':  'neutral',
                    'title': name,
                    'meta':  _('No-show · credit not returned'),
                })
                if paid_with_credit:
                    events.append({
                        'when':  booking.booking_date,
                        'delta': -1,
                        'kind':  'spend',
                        'title': name,
                        'meta':  _('Class booked'),
                    })
            else:
                events.append({
                    'when':  booking.booking_date,
                    'delta': -1 if paid_with_credit else 0,
                    'kind':  'spend' if paid_with_credit else 'neutral',
                    'title': name,
                    'meta':  _('Class booked') if paid_with_credit
                             else _('Class booked · covered by subscription'),
                })

        events = [e for e in events if e['when']]
        events.sort(key=lambda e: e['when'])

        # Anchor the running balance on the live total so the top row is
        # always the number the rest of the app shows.
        balance = self._credit_total(partner) - sum(e['delta'] for e in events)
        for event in events:
            balance += event['delta']
            event['balance'] = balance

        events.reverse()  # newest first for display
        return events

    # ══════════════════════════════════════════════════════════
    #  PACKAGES & SUBSCRIPTIONS  (bottom-nav tab 3)
    # ══════════════════════════════════════════════════════════

    @http.route('/my/packages', type='http', auth='user', website=True, sitemap=False)
    def packages_list(self, tab=None, discipline=None, **kw):
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        _ = request.env._
        partner = request.env.user.partner_id
        # Back from a card payment that went through, with a fixed-class
        # membership still owed its weekly hours: straight on to choosing
        # them, as a signed checkout already does. Every card payment lands
        # here, and this page never asked - so card buyers paid for reserved
        # classes nobody booked.
        #
        # Only when what she just paid IS that membership (or its renewal).
        # A member still missing her hours who buys a pack by card has come
        # back for the pack, and is shown it; Home keeps asking about the
        # hours.
        if kw.get('from_payment') and self._recent_payment_state(partner) == 'done':
            owed = self._clase_fija_subs_needing_slots(partner)
            if owed and self._recent_payment_paid_for(partner, owed):
                return request.redirect('/my/fixed-class')
        # Back from paying for a pack: open the tab the pack is on, not the
        # single classes.
        if tab is None and kw.get('from_payment'):
            paid_lines = self._recent_payment_tx(partner).sale_order_ids.order_line
            if any(l.product_id.fitness_is_package
                   and l.product_id.fitness_class_count > 1
                   for l in paid_lines):
                tab = 'packages'
        # Classes is the first tab, so it is also what the bare URL shows.
        # 'packages' has to be matched explicitly now that it is no longer the
        # fallback - ?tab=packages was already a live link before this change.
        active_tab = ('subscriptions' if tab == 'subscriptions'
                      else 'packages' if tab == 'packages'
                      else 'classes')
        # Pre-select a discipline chip so a link can land on Reformer only.
        # The chips already filter client-side and corelab.js applies whichever
        # one carries mv-active on load, so marking it server-side is the whole
        # mechanism - nothing new to filter, just a different starting chip.
        active_chip = discipline if discipline in ('barre', 'reformer', 'any') else 'all'

        if active_tab == 'subscriptions':
            domain = [('fitness_is_subscription_plan', '=', True)]
        elif active_tab == 'classes':
            domain = [('fitness_is_package', '=', True), ('fitness_class_count', '<=', 1)]
        else:
            domain = [('fitness_is_package', '=', True), ('fitness_class_count', '>', 1)]
        # A courtesy class is given, never sold. It is a one-class package so
        # it would otherwise sit on the Classes tab at zero euros, which is an
        # invitation. sale_ok does not keep it out - these domains never asked
        # about it, which is why two products with sale_ok=False were on sale
        # here until somebody tested buying one.
        domain = domain + [('fitness_is_courtesy', '=', False)]
        # Orders sell variants, so a product whose variants are all archived
        # has nothing to sell and no card. Archived variants do not count.
        domain = domain + [('product_variant_ids', 'any', [('active', '=', True)])]

        # Smallest first, then up. Ordering by price alone shuffled the pack
        # sizes together - Barre came out 5, 2, 10, 4, 6 - so a student
        # comparing options had to read every card to find the next size up.
        # Price stays as the tiebreak, which keeps the plain pack ahead of the
        # Privado and Duo versions of the same size.
        #
        # The sort key is what the student ends up with, which is not what any
        # single column holds. A combined pack stores its count once and grants
        # it twice, once per pool, so "2 + 2" is four classes and belongs
        # between the 3 and the 5 - not at the front as a "2".
        if active_tab == 'classes':
            # Include sale_ok=False (Privadas/Duo) — they show as contact-only
            products = request.env['product.template'].sudo().search(
                domain + [('active', '=', True)],
                order='fitness_class_type, list_price',
            )
        else:
            products = request.env['product.template'].sudo().search(
                domain + [('active', '=', True), ('sale_ok', '=', True)],
                order='fitness_class_type, list_price',
            )

        def _pools(product):
            return 2 if product.fitness_secondary_class_type else 1

        def _sort_key(product):
            if active_tab == 'subscriptions':
                # Unlimited plans carry an allowance of zero, so sorting on the
                # allowance alone would file them as the smallest thing on
                # offer. They are the largest, and go last in their discipline.
                return (product.fitness_class_type or '',
                        1 if product.is_unlimited else 0,
                        (product.weekly_class_allowance or 0) * _pools(product),
                        product.list_price or 0.0)
            return (product.fitness_class_type or '',
                    (product.fitness_class_count or 0) * _pools(product),
                    product.list_price or 0.0)

        # Display order only. Nothing here touches what a purchase stores or
        # grants - that is fitness_class_count per pool, exactly as before.
        products = products.sorted(key=_sort_key)
        products = products.filtered(
            lambda p: 'discontinued' not in (p.name or '').lower()
        )
        # A spent trial is not offered again in any form. These being the only
        # single-class products, that means she sees packs and memberships and
        # nothing else - which is the studio's decision, taken knowing it
        # leaves no way to buy one class on its own.
        products = products.filtered(
            lambda p: not self._hidden_from_shop(partner, p)
        )
        contact_only_ids = frozenset(p.id for p in products if not p.sale_ok)

        # Which cards get a one-tap Book button, and which have already been
        # used. Worked out here in two passes over the products rather than
        # asked per card in the template, which would be a query a card.
        free_ids = frozenset(p.id for p in products
                             if self._is_free_for(partner, p))
        claimed_ids = frozenset(
            p.id for p in products
            if p.id in free_ids and self._free_already_claimed(partner, p))

        # A spent trial carries no special state of its own any more. It is
        # simply a product this student is not entitled to for free, which
        # _is_free_for has already decided - so it falls through to the same
        # price-and-Buy card as any other class and needs nothing here, and
        # stays on the page afterwards exactly as every other product does.

        # Only the trial is priced per student, and the price tag renders
        # from the product, which cannot know whose trial is spent. Hand it
        # the answer rather than teaching the product about students.
        student_price = {}
        for p in products:
            if self._is_trial_product(p):
                student_price[p.id] = self._student_price(partner, p)
        # The studio's one trial rule (fitness.trial.request
        # ._free_trial_refusal), the same question Record a walk-in and
        # approval ask. Trials she has had are already filtered out above.
        trial_ids = frozenset(
            p.id for p in products
            if self._is_trial_product(p) and self._free_trial_allowed(partner, p))
        # Every trial is requested, never booked from the shop. The card used
        # to open the schedule filtered to the discipline, and tapping a class
        # there claimed the entitlement on the spot - so a Barre trial was
        # spent without the studio ever seeing the request, and the student
        # could land in a class nobody had placed them in. Both disciplines
        # go to the same form now.
        trial_href = {
            p.id: '/my/trial?%s' % urlencode(
                {'class_interest': p.fitness_class_type or 'reformer'})
            for p in products if p.id in trial_ids
        }

        # The cards' own headings, so the note above them can use the same
        # words. Falls back to the discipline, which is a proper noun in every
        # language we serve - and if a product is missing its card is not on
        # the page either, so the note is not shown at all.
        trial_names = {'barre': 'Barre', 'reformer': 'Reformer'}
        for p in self._trial_products():
            if p.fitness_class_type in trial_names:
                trial_names[p.fitness_class_type] = p.name or trial_names[p.fitness_class_type]

        # A trial is requested, not booked, so "already claimed" does not
        # describe it while the studio is still deciding: a pending request
        # creates no order, so nothing here suppressed the button and the card
        # invited a second request as though the first had not happened. Asked
        # per discipline, because that is what a request is for - an open
        # Barre request must not silence the Reformer card, or the reverse.
        # Per student, not per discipline. A student with a Reformer request
        # still open could open the Barre card, fill the whole form in and
        # only be refused at submit - the form and /trial/submit have always
        # asked per student. The card now says what the form will say.
        # Only while the trial is still hers to claim. These products are
        # also the only single-class products the studio sells, so gating them
        # on an open request alone left a student who had already used her
        # trial unable to buy a class at all - not the free one, which is
        # right, and not the paid one either, which is not. An open request
        # says nothing about whether she may buy an ordinary class.
        pending_trial_ids = frozenset(
            p.id for p in products
            if self._is_trial_product(p)
            and not self._trial_entitlement_used(partner)
            and self._pending_trial_request(partner))

        # Products this student has already asked to pay for in cash and is
        # not yet approved for. Offering Buy again beside an outstanding
        # request invites her to order the same membership twice and turn up
        # owing double - and the second request looks identical to the first
        # on the studio's list, so nobody can tell which one she paid for.
        # A card or Bizum payment the bank has not settled yet is the same
        # case: Renew beside it is a second payment for the same period.
        pending_cash_ids = (self._pending_cash_product_ids(partner)
                            | self._pending_online_product_ids(partner))

        pkg_meta = {}
        for p in products:
            parts = []
            # A combined pack is two pools, and the second one was missing
            # from this line entirely: "1 + 2 per week" announced itself as
            # "1 class per week", which is the Barre half of a plan that
            # gives three classes. Say both rooms by name, so the number a
            # student reads is the number they get.
            combo = bool(p.fitness_secondary_class_type)
            if active_tab in ('packages', 'classes'):
                if combo and p.fitness_secondary_class_count:
                    parts.append(_('%(a)d %(x)s + %(b)d %(y)s') % {
                        'a': p.fitness_class_count,
                        'x': self._discipline_label(p.fitness_class_type or 'any'),
                        'b': p.fitness_secondary_class_count,
                        'y': self._discipline_label(p.fitness_secondary_class_type),
                    })
                elif p.fitness_class_count:
                    parts.append((_('%d class') % p.fitness_class_count) if p.fitness_class_count == 1
                                 else (_('%d classes') % p.fitness_class_count))
                if p.fitness_validity_days:
                    parts.append((_('%d day') % p.fitness_validity_days) if p.fitness_validity_days == 1
                                 else (_('%d days') % p.fitness_validity_days))
            else:
                if p.is_unlimited:
                    parts.append(_('Unlimited classes'))
                elif combo and p.fitness_secondary_weekly_allowance:
                    parts.append(_('%(a)d %(x)s + %(b)d %(y)s per week') % {
                        'a': p.weekly_class_allowance,
                        'x': self._discipline_label(p.fitness_class_type or 'any'),
                        'b': p.fitness_secondary_weekly_allowance,
                        'y': self._discipline_label(p.fitness_secondary_class_type),
                    })
                elif p.weekly_class_allowance:
                    parts.append((_('%d class per week') % p.weekly_class_allowance)
                                 if p.weekly_class_allowance == 1
                                 else (_('%d classes per week') % p.weekly_class_allowance))
                cadence = self._plan_cadence_label(p)
                if cadence:
                    parts.append(cadence)
            pkg_meta[p.id] = ' · '.join(parts)

        # Group by the disciplines that actually exist in the data.
        groups = []
        for disc in self._disciplines_in(products):
            members = products.filtered(
                lambda p, d=disc: (p.fitness_class_type or 'any') == d
            )
            if members:
                groups.append({'key': disc, 'label': self._discipline_label(disc), 'products': members})

        # Chips mirror the disciplines present, so no dead filters appear.
        chips = [{'key': 'all', 'label': _('All')}]
        for disc in self._disciplines_in(products):
            if disc != 'any':
                chips.append({'key': disc, 'label': self._discipline_label(disc)})

        # D6: which products she already holds. Read from the one renewal
        # rule the desk and the reminder use: held and running outside the
        # renewal window -> Active (badge, button disabled); inside it, or
        # ended -> Renew; never held -> Buy.
        active_product_tmpl_ids = set()
        renewable_product_tmpl_ids = set()
        for prod in products:
            if not (prod.fitness_is_package or prod.fitness_is_subscription_plan):
                continue
            renewal = partner._fitness_renewal_state(prod)['state']
            if renewal == 'active':
                active_product_tmpl_ids.add(prod.id)
            elif renewal == 'renewable':
                renewable_product_tmpl_ids.add(prod.id)

        full_name = partner.name or ''
        student_name = full_name.split()[0] if full_name else full_name

        credit = self._primary_credit(partner.id)
        credit_line = None
        if credit:
            if credit.get('is_trial'):
                # The pool carries its own sentence. Formatting it as "%d
                # credits" like the others called an unclaimed trial "1
                # credits" - wrong twice over: it is not a credit, and it is
                # not plural.
                credit_line = credit.get('credits_available_text') or credit['label']
            elif credit.get('total'):
                credit_line = _('%(remaining)s / %(total)s credits') % {
                    'remaining': credit['remaining'], 'total': int(credit['total']),
                }
            else:
                credit_line = _('%d credits') % credit['remaining']

        trial_spent = self._trial_entitlement_used(partner)
        trial_spent_note = self._trial_spent_note(partner) if trial_spent else None

        return request.render('fitness_portal.portal_packages', {
            'active_tab':               active_tab,
            'lbl_registration':         self._registration_label(),
            'groups':                   groups,
            'chips':                    chips,
            'active_chip':              active_chip,
            'products':                 products,
            'pkg_meta':                 pkg_meta,
            'active_product_tmpl_ids':  active_product_tmpl_ids,
            'renewable_product_tmpl_ids': renewable_product_tmpl_ids,
            'lbl_renew':                _('Renew'),
            'contact_only_ids':         contact_only_ids,
            'free_ids':                 free_ids,
            'claimed_free_ids':         claimed_ids,
            'pending_trial_ids':        pending_trial_ids,
            'pending_cash_ids':         pending_cash_ids,
            'lbl_cash_pending':         _('Waiting for your payment'),
            'lbl_cash_pending_note':    _('Come to the studio to pay and we '
                                          'will activate it.'),
            'lbl_trial_pending':        _('Request sent'),
            'student_price':            student_price,
            # Trials claimable right now, and where their card points. Kept
            # apart from free_ids: free is a price, trial is a mechanism, and
            # only the trial is claimed by booking a class.
            'trial_ids':                trial_ids,
            'trial_href':               trial_href,
            # Says what the button does, not what the next page contains.
            'lbl_request_trial':        _('Book'),
            # Was a literal in the template, so it stayed English in Spanish
            # and Catalan. Harmless while only a bought package showed it;
            # Part D puts it on the trial card, where every student sees it.
            'lbl_active':               _('Active'),
            # The contact-only cards (the private classes) used to
            # carry this word as a bare literal in the template, so it
            # stayed English in a Spanish shop.
            'lbl_contact':              _('Contact'),
            # A free trial is actually on offer to this student: one of the
            # trial products is priced at zero for them. The note above the
            # cards is about that offer, so it is what the note hangs on.
            'trial_offered':            bool(set(student_price) & free_ids),
            # ...but she may have already chosen. The cards themselves say
            # "Request sent"; the note above them went on saying "choose
            # Barre or Reformer" beside them.
            'trial_pending':            self._trial_awaiting_studio(partner),
            # Her trial entitlement is spent and the cards that were it are
            # gone with it, so the Classes tab shows only the private and duo
            # options - not empty, but with nothing ordinary on it and no
            # reason given. Without this she reads a shop that looks broken,
            # which is the same confusion this change set out to remove.
            # The note says "trial classes", not "free class", deliberately:
            # the trial is free only until 30 Sep 2026, and the studio may
            # still gift a second one by hand from the back office. The word
            # that stays true either way is "trial". It also points at a
            # class as well as packs and memberships, because the privates
            # left on the tab are real things she can still buy.
            'trial_spent':              trial_spent,
            'lbl_trial_spent':          _('You have already used your trial '
                                          'classes. Choose a pack, a '
                                          'membership or a class to keep '
                                          'training.'),
            # Which of the three notes above the emptied tab applies. Telling
            # a student who already holds a pack to "choose a pack" is the
            # same species of wrong the note was added to fix, just aimed at
            # a different group - and on the restore it was the larger group.
            'trial_spent_note':         trial_spent_note,
            # Said once, above the two trial cards, because a student who takes
            # the wrong one has spent the only one they get.
            # Names the two products rather than the two disciplines. This
            # note sits above a page that also sells Barre Single, Reformer
            # Single and privates, where "choose Barre or Reformer" reads as
            # though any class in either room were free. The names come from
            # the products: spelled out in the sentence they went through the
            # translator as English, so the note said "Barre Trial Class" over
            # a card headed "Clase de prueba de Barre".
            'lbl_trial_pick_one':       _('Your first class is free - choose '
                                          '%(barre)s or %(reformer)s. One trial '
                                          'per student, so pick the one you '
                                          'want to try.') % trial_names,

            'booked':                   bool(kw.get('booked')),
            # A free trial is still a seat somebody else cannot take,
            # and a late cancellation spends the one free class she
            # gets - so the rule belongs here as much as anywhere.
            'lbl_cancel_policy':        self._cancel_policy_label(),
            'lbl_cancel_forfeit':       self._cancel_forfeit_label(),
            # Read by the registration card, which the Memberships tab alone shows.
            'lbl_fee_window':           (self._fee_window_label()
                                         if active_tab == 'subscriptions' else ''),
            # The opt-in ask on this page's success states. Only a
            # logged-in student reaches this route at all (auth='user').
            **self._notif_labels(),
            'error_msg':                kw.get('error') or '',
            'lbl_book_free':            _('Book'),
            'lbl_price_free':           _('Free'),
            'lbl_free_used':            _('Already used'),
            'lbl_free_terms':           _('Free — booking accepts the Terms'),
            'primary_credit':           credit,
            'credit_line':              credit_line,
            'student_name':             student_name,
            'bought':                   bool(kw.get('bought')),
            # She has asked to pay at the desk. Said on the page she lands on
            # rather than only in an email, because the 24 hours start now and
            # she is looking at the screen now.
            'cash_requested':           bool(kw.get('cash_requested')),
            # She came back to a checkout she has already used.
            'cash_pending':             bool(kw.get('cash_pending')),
            'payment_state':            (
                self._recent_payment_state(partner)
                if kw.get('from_payment') else None),
            'lbl_paid_head':            _('Payment received.'),
            # A private class is booked by the studio: not "ready to book".
            'lbl_paid':                 (
                _('Your private class is confirmed. The studio will contact '
                  'you to arrange the day and time.')
                if kw.get('from_payment')
                and self._recent_purchase_is_private(partner)
                else _('Your classes are ready to book.')),
            'lbl_paying_head':          _('Payment in progress.'),
            'lbl_paying':               _('Your bank has not confirmed it yet. We will tell you as soon as it goes through - you do not need to pay again.'),
            'lbl_pay_failed_head':      _('That payment was not completed.'),
            # Deliberately NOT "nothing has been charged". Production has an
            # order sitting on two draft transactions with Stripe saying the
            # money was taken, so that sentence can be false at exactly the
            # moment a student is reading it. This says what we know and
            # gives her somewhere to go.
            'lbl_pay_failed':           _('You can try again, or pay at the '
                                          'studio. If you see a charge in '
                                          'your bank, write to us and we will '
                                          'sort it out.'),
            'lbl_cash_already':         _('You have already asked to pay for '
                                          'this at the studio. Come and pay '
                                          'and we will activate it.'),
            'lbl_cash_requested_head':  _('Reserved for you.'),
            'lbl_cash_requested':       _('Come to the studio within 24 hours '
                                          'to pay, and we will activate it '
                                          'straight away. Nothing is charged '
                                          'until then.'),
            'empty_msg':                (_('No subscriptions available right now.') if active_tab == 'subscriptions'
                                         else _('No classes available right now.') if active_tab == 'classes'
                                         else _('No packages available right now.')),
        })

    @http.route('/my/packages/<int:product_id>', type='http', auth='user',
                website=True, sitemap=False)
    def package_detail(self, product_id, **kw):
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        product = request.env['product.template'].sudo().browse(product_id)
        if not product.exists() or not product.active or not self._is_buyable(product):
            return request.redirect('/my/packages')
        # Hidden means hidden, including to somebody who kept the link or
        # typed the id. The card is gone from the shop; the page behind it
        # must not still sell her the class.
        if self._hidden_from_shop(request.env.user.partner_id, product):
            return request.redirect('/my/packages')

        # A product the studio does not sell - a free class it gives at the
        # desk, a private class it arranges - has no page to buy it from.
        # Reached by a kept or typed link, the page used to offer "Book"
        # for a price of nothing, and the button did nothing. The holder of
        # a live one sees what she holds and where to use it; anybody else
        # is told there is no such page.
        held = None
        if not product.sale_ok:
            held = self._held_not_for_sale(
                request.env.user.partner_id, product)
            if not held:
                raise request.not_found()

        is_sub = bool(product.fitness_is_subscription_plan)
        partner = request.env.user.partner_id
        _ = request.env._
        parts = []
        if is_sub:
            if product.is_unlimited:
                parts.append(_('Unlimited classes'))
            elif product.weekly_class_allowance:
                parts.append((_('%d class per week') % product.weekly_class_allowance)
                             if product.weekly_class_allowance == 1
                             else (_('%d classes per week') % product.weekly_class_allowance))
            cadence = self._plan_cadence_label(product)
            if cadence:
                parts.append(cadence)
        else:
            if product.fitness_class_count:
                parts.append((_('%d class') % product.fitness_class_count) if product.fitness_class_count == 1
                             else (_('%d classes') % product.fitness_class_count))
            if product.fitness_validity_days:
                parts.append((_('%d day') % product.fitness_validity_days) if product.fitness_validity_days == 1
                             else (_('%d days') % product.fitness_validity_days))
        meta = ' · '.join(parts)

        # Check if student holds an active instance of this product
        active_info = None
        lang_code = (request.lang.code if request.lang else None) or studio_lang(request.env)

        def _fmt_date(d):
            if not d:
                return ''
            if isinstance(d, _dt_cls):
                d = d.date()
            if _BABEL_OK:
                try:
                    return _babel_format_date(d, format='d MMM yyyy', locale=lang_code)
                except Exception:
                    pass
            return d.strftime('%d/%m/%Y')

        if is_sub:
            active_sub = request.env['sale.order'].sudo().search([
                ('partner_id', '=', partner.id),
                ('is_subscription', '=', True),
                ('subscription_state', '=', '3_progress'),
                ('order_line.product_id.product_tmpl_id', 'in',
                 product._fitness_held_as().ids),
            ], limit=1)
            if active_sub:
                raw_date = active_sub.start_date or active_sub.date_order
                active_info = {
                    'order':    active_sub,
                    'date_str': _fmt_date(raw_date),
                    'ref':      active_sub.name,
                }
        else:
            # The shared spendable rule, narrowed to this product: a line
            # on a cancelled order is not hers to be told "Restante 5 / 5"
            # about.
            SOL = request.env['sale.order.line'].sudo()
            active_line = SOL.search(
                SOL._fitness_spendable_domain(partner=partner)
                + [('product_id.product_tmpl_id', '=', product.id)],
                order='fitness_validity_end_date asc nulls last', limit=1)
            if active_line:
                active_info = {
                    'order':             active_line.order_id,
                    'date_str':          _fmt_date(active_line.order_id.date_order),
                    'ref':               active_line.order_id.name,
                    'credits_remaining': active_line.fitness_remaining_classes,
                    'credits_total':     active_line.fitness_original_class_count,
                    'validity_end_str':  _fmt_date(active_line.fitness_validity_end_date),
                }

        # Not for sale and held: what she holds, read from the record that
        # passed the check above, and a way to use it. Only this branch sets
        # these keys, so every page for sale renders exactly as before.
        held_extra = {}
        if held:
            if not is_sub:
                active_info = {
                    'order':             held.order_id,
                    'date_str':          _fmt_date(held.order_id.date_order),
                    'ref':               held.order_id.name,
                    'credits_remaining': held.fitness_remaining_classes,
                    'credits_total':     held.fitness_original_class_count,
                    'validity_end_str':  _fmt_date(held.fitness_validity_end_date),
                }
            disc = product.fitness_class_type
            held_extra = {
                'covers_str': ' · '.join(filter(None, [
                    {'barre': _('Barre'), 'reformer': _('Reformer')}.get(disc),
                    {'group': _('Group classes'),
                     'private': _('Private classes')}.get(
                        product.fitness_session_type),
                ])),
                # A private class is booked by the studio, so there is
                # nothing for her to book from here.
                'book_href': (False if product.fitness_session_type == 'private'
                              else '/my/studio?discipline=%s' % disc
                              if disc in ('barre', 'reformer')
                              else '/my/studio'),
                'held_private': product.fitness_session_type == 'private',
                'lbl_private_by_studio': _(
                    'Private classes are arranged by the studio. '
                    'The studio will contact you.'),
                'lbl_covers': _('Covers'),
                'lbl_book_class': _('Book a class'),
            }

        full_name = partner.name or ''
        # The same rule as the shop card: while a payment for it is waiting -
        # cash at the desk, card or Bizum with the bank - the page says so
        # instead of offering to take a second one.
        payment_pending = product.id in (self._pending_cash_product_ids(partner)
                                         | self._pending_online_product_ids(partner))
        can_renew = bool(
            (product.fitness_is_package or product.fitness_is_subscription_plan)
            and not payment_pending
            and partner._fitness_renewal_state(product)['state'] == 'renewable')
        return request.render('fitness_portal.portal_package_detail', dict(held_extra, **{
            'product':         product,
            'meta':            meta,
            'is_subscription': is_sub,
            'back_url':        ('/my/packages?tab=subscriptions' if is_sub
                               else '/my/packages?tab=classes' if (
                                   product.fitness_is_package and product.fitness_class_count and product.fitness_class_count <= 1
                               ) else '/my/packages?tab=packages'),
            'ct':              product.fitness_class_type or 'any',
            # The detail page gets the same one-tap Book button as the card.
            'is_free':         self._is_free_for(partner, product),
            'is_trial':        bool(self._is_trial_product(product)
                                    and self._free_trial_allowed(partner, product)),
            'trial_href':      '/my/trial?%s' % urlencode(
                {'class_interest': product.fitness_class_type or 'reformer'}),
            'lbl_request_trial': _('Book'),
            # The price tag renders from the product, which cannot know whose
            # trial is already spent. See _student_price.
            'price_override':  (self._student_price(partner, product)
                                if self._is_trial_product(product) else None),
            # Same rule as the shop grid: while the studio still has any
            # open request from this student, the product page says so rather
            # than offering to take another one. Asked per student and not
            # per discipline, because the form behind the button refuses per
            # student - offering Barre to somebody with a Reformer request
            # open only walks them into a refusal after they have typed.
            'trial_pending':   bool(self._is_trial_product(product)
                                    and not self._trial_entitlement_used(partner)
                                    and self._pending_trial_request(partner)),
            'lbl_trial_pending': _('Request sent'),
            'free_claimed':    (self._is_free_for(partner, product)
                                and self._free_already_claimed(partner, product)),
            'lbl_book_free':   _('Book'),
            'lbl_price_free':  _('Free'),
            'lbl_free_used':   _('Already used'),
            'lbl_free_terms':  _('Free — booking accepts the Terms'),
            'error_msg':       kw.get('error') or '',
            'student_name':    full_name.split()[0] if full_name else '',
            'primary_credit':  self._primary_credit(partner.id),
            'active_info':     active_info,
            'can_renew':       can_renew,
            'payment_pending': payment_pending,
            'lbl_renew':       _('Renew'),
            'lbl_cash_pending': _('Waiting for your payment'),
            'lbl_status':      _('Status'),
            'lbl_active':      _('Active'),
            'lbl_purchased':   _('Purchased'),
            'lbl_remaining':   _('Remaining'),
            'lbl_classes':     _('classes'),
            'lbl_valid_until': _('Valid until'),
            'lbl_order':       _('Order'),
            'lbl_price':       _('Price'),
        }))

    @staticmethod
    def _held_not_for_sale(partner, product):
        """Her live holding of a product the studio does not sell, if any.

        A pack line by the one spendable rule (classes left, in date, on a
        confirmed order); a membership that is running. Anything else -
        used up, expired, cancelled, or never hers - is nothing.
        """
        if product.fitness_is_subscription_plan:
            return request.env['sale.order'].sudo().search([
                ('partner_id', '=', partner.id),
                ('is_subscription', '=', True),
                ('subscription_state', '=', '3_progress'),
                ('order_line.product_id.product_tmpl_id', '=', product.id),
            ], limit=1)
        SOL = request.env['sale.order.line'].sudo()
        return SOL.search(
            SOL._fitness_spendable_domain(partner=partner)
            + [('product_id.product_tmpl_id', '=', product.id)],
            order='fitness_validity_end_date asc nulls last', limit=1)

    # Legacy POST target — the Buy button is now a link to the payment step.
    @http.route('/my/packages/<int:product_id>/buy', type='http', auth='user',
                website=True, sitemap=False, methods=['POST'])
    def packages_buy(self, product_id, **kw):
        return request.redirect(f'/my/packages/{product_id}/checkout')

    @http.route('/my/packages/<int:product_id>/book-free', type='http', auth='user',
                website=True, sitemap=False, methods=['POST'])
    def packages_book_free(self, product_id, **kw):
        """Book a free item in one tap, with no page in between.

        A checkout page exists to collect a payment method and a signature.
        A free trial has neither to collect, so the page was a screen whose
        only content was a button - the student tapped Buy to reach it and
        tapped again to leave. This is that second tap, moved onto the first.

        Every check the checkout route made still runs here, on the server:
        the price is read from the product rather than taken from the request,
        and the once-per-student rule is applied before anything is created.
        Losing the page must not mean losing the guards.
        """
        _ = request.env._
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        partner = request.env.user.partner_id
        product = request.env['product.template'].sudo().browse(product_id)
        back = kw.get('back') or '/my/packages'
        if not back.startswith('/my/'):
            back = '/my/packages'          # never bounce off-site on our say-so

        def fail(msg):
            return request.redirect('%s%serror=%s' % (
                back, '&' if '?' in back else '?', quote(msg)))

        if not product.exists() or not product.active or not product.sale_ok                 or not self._is_buyable(product):
            return request.redirect('/my/packages')

        # Both trials are self-service now. A logged-in student has an account,
        # so there is nothing for the studio to review before it can book: the
        # old Pending/Contacted/Scheduled round trip existed for people with no
        # account, and it still serves them from the public site.

        # A trial is not claimed here at all any more, whatever is posted.
        # The class is what claims it, so this hands them the timetable rather
        # than an entitlement - there is one way in, and this is not it.
        if self._is_trial_product(product):
            return request.redirect('/my/studio?%s' % urlencode(
                {'discipline': product.fitness_class_type or 'reformer'}))

        # Free is decided here, never by the form. A posted product id for
        # something that costs money goes to the paid flow.
        if not self._is_free_for(partner, product):
            return request.redirect(f'/my/packages/{product.id}/checkout')

        # One free trial per student, whichever discipline they picked. Checked
        # across both products, so taking the Barre trial spends the Reformer
        # one too - they are a single entitlement, not one of each.
        if self._is_trial_product(product):
            if self._trial_entitlement_used(partner):
                return fail(_('You have already used your free trial. '
                              'It is one per student, Barre or Reformer.'))
        elif self._free_already_claimed(partner, product):
            return fail(_('You have already used this free trial. '
                          'It is available once per student.'))

        order = self._create_order(partner, product, 'free')
        if not order:
            return request.redirect('/my/packages')
        if not self._order_is_free(order):
            # the product said free and the order disagrees; trust the order
            _logger.warning(
                '[CHECKOUT] Direct free booking for order %s totals %s; '
                'sending it to the paid flow instead.', order.name, order.amount_total)
            return request.redirect(f'/my/packages/pay/{order.id}')

        order.sudo().write({
            'signed_by': request.env.user.partner_id.name,
            'signed_on': fields.Datetime.now(),
            'fitness_terms_accepted_on': fields.Datetime.now(),
        })
        order.sudo().action_confirm()
        _logger.info('[CHECKOUT] Free order %s booked in one tap for partner %s '
                     '(product %s).', order.name, partner.id, product.id)
        self._notify_admins_of_purchase(order)

        # A trial is only worth having once it is on the timetable, so the
        # student is taken straight to the classes they can now book, in the
        # discipline they just chose, rather than back to the shop to work out
        # what to do next.
        if self._is_trial_product(product):
            disc = product.fitness_class_type or ''
            return request.redirect(
                '/my/studio?trial=1&discipline=%s' % quote(disc))
        return request.redirect('/my/packages?booked=1')

    # ══════════════════════════════════════════════════════════
    #  PURCHASE FLOW — step 2 "Payment", step 3 "Sign"
    # ══════════════════════════════════════════════════════════

    @http.route('/my/packages/<int:product_id>/checkout', type='http', auth='user',
                website=True, sitemap=False, methods=['GET', 'POST'])
    def checkout_payment(self, product_id, **kw):
        """Step 2 — Terms acceptance + payment. If an online provider (Stripe)
        is active the student is forwarded to the Stripe payment page instead
        of the old manual bank-transfer/Bizum instructions."""
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        _ = request.env._
        partner = request.env.user.partner_id
        product = request.env['product.template'].sudo().browse(product_id)


        if not product.exists() or not product.active or not self._is_buyable(product):
            return request.redirect('/my/packages')
        if not product.sale_ok:
            # Her plan is off sale: she renews it on the plan that took its
            # place, so Renew on its own page leads there.
            onto = product._fitness_renews_as()
            if onto != product and partner._fitness_renewal_state(product)['state'] != 'none':
                return request.redirect('/my/packages/%d/checkout' % onto.id)
            return request.redirect('/my/packages')
        # The same rule the card and the product page apply, applied here too.
        # Both of those already refuse a trial this student has taken, but
        # this route is reachable on its own - a kept link, a back button, a
        # typed id - and without this it would happily sell a third trial to
        # somebody who has had both. Checked on the buyer rather than the
        # product, because the answer is different per student.
        if self._hidden_from_shop(partner, product):
            return request.redirect('/my/packages')
        # A plan she holds and that is still running outside the renewal
        # window is not sold to her again: the card says Active and has no
        # button, and a kept link or a typed URL must not get round that.
        # Inside the window, or once it has ended, this is a renewal and the
        # normal purchase goes ahead.
        if partner._fitness_renewal_state(product)['state'] == 'active':
            return request.redirect('/my/packages/%d' % product.id)

        # Determine whether any enabled/test online payment provider is configured.
        online_providers = request.env['payment.provider'].sudo().search([
            ('state', 'in', ('enabled', 'test')),
            ('company_id', '=', request.env.company.id),
        ])
        use_online = bool(online_providers)

        # A free item has no checkout step at all any more, so the page is not
        # merely unlinked - reaching it by URL sends you back to the product,
        # where the Book button is. Leaving it renderable would have left two
        # ways to book the same thing, one of them the screen this removed.
        if self._is_free_for(partner, product):
            return request.redirect('/my/packages/%d' % product.id)

        # Already waiting to pay for this one in cash. Hiding the card is not
        # enough on its own - the checkout has its own URL, and a student who
        # backs into it from history would otherwise raise a second request
        # for the same thing and owe double.
        if product.id in self._pending_cash_product_ids(partner):
            return request.redirect('/my/packages?cash_pending=1')
        # Her card or Bizum payment for it is still with the bank. The shop
        # page then says "Payment in progress... you do not need to pay
        # again" - the same words she sees coming back from the payment.
        if product.id in self._pending_online_product_ids(partner):
            return request.redirect('/my/packages?from_payment=1')

        # The plan the student picked, validated against what was offered. It
        # is read on GET as well as POST so choosing one can re-render the
        # page with that plan's totals before anything is committed.
        selected_plan = self._selected_plan(product, kw.get('plan_id'))

        error_msg = None
        method = kw.get('payment_method')
        if request.httprequest.method == 'POST':
            # Cash is offered whether or not Stripe is on, and is answered
            # before the online branch for exactly that reason: a student who
            # has chosen to pay at the desk must not be handed a card form
            # because a provider happens to be configured.
            #
            # Nothing is confirmed here. The order stays draft, mints no
            # credits and books nothing; it becomes real when somebody at the
            # desk says the money arrived. That is the whole point of the
            # flow - the studio is not extending credit to anyone.
            if method == 'cash':
                if not kw.get('terms_accepted'):
                    error_msg = _('Please accept the Terms and Conditions to continue.')
                else:
                    order = self._create_order(partner, product, 'cash',
                                               plan=selected_plan)
                    if not order:
                        return request.redirect('/my/packages')
                    order.sudo().write({
                        'fitness_cash_requested_on': fields.Datetime.now(),
                        'fitness_terms_accepted_on': fields.Datetime.now(),
                    })
                    _logger.info(
                        '[CASH] %s requested by partner %s for product %s '
                        '(%s) - waiting on payment at the desk.',
                        order.name, partner.id, product.id,
                        order.amount_total)
                    self._notify_admins_of_cash_request(order)
                    return request.redirect('/my/packages?cash_requested=1')
            elif use_online:
                # Online (Stripe) path: only terms acceptance needed.
                if not kw.get('terms_accepted'):
                    error_msg = _('Please accept the Terms and Conditions to continue.')
                else:
                    order = self._create_order(partner, product, 'stripe',
                                               plan=selected_plan)
                    if not order:
                        return request.redirect('/my/packages')
                    return request.redirect(f'/my/packages/pay/{order.id}')
            else:
                # Manual fallback path: payment method + terms.
                if method not in PAYMENT_METHODS:
                    error_msg = _('Please choose a payment method.')
                elif not kw.get('terms_accepted'):
                    error_msg = _('Please accept the Terms and Conditions to continue.')
                else:
                    order = self._create_order(partner, product, method,
                                               plan=selected_plan)
                    if not order:
                        return request.redirect('/my/packages')
                    return request.redirect(f'/my/checkout/{order.id}/sign')

        is_subscription = bool(product.fitness_is_subscription_plan)
        full_name = partner.name or ''
        return request.render('fitness_portal.portal_checkout_payment', {
            'product':            product,
            **self._checkout_totals(product, partner, selected_plan),
            'is_subscription':    is_subscription,
            'plan_options':       self._plan_options(
                product, partner, selected_plan) if is_subscription else [],
            'selected_plan_id':   selected_plan.id if selected_plan else False,
            'lbl_plan_heading':   _('Choose how you pay'),
            'lbl_plan_waiver':    _('Registration fee waived'),
            'lbl_matricula':      _('Registration (one-off)'),
            'step':               'payment',
            'selected_method':    method if method in PAYMENT_METHODS else None,
            'payment_details':    self._payment_details(),
            'error_msg':          error_msg,
            'back_url':           f'/my/packages/{product.id}',
            'student_name':       full_name.split()[0] if full_name else '',
            # Names the method, not just the place. "Pay at the studio"
            # reads as "settle up when you are there, somehow" - a student
            # could reasonably expect to tap a card. The studio takes cash
            # only for this, and finding that out at the desk costs her the
            # trip.
            'lbl_pay_at_studio':  _('Pay cash at the studio'),
            'lbl_pay_at_studio_note': _('Reserve it now and pay in cash when '
                                        'you come in. You have 24 hours.'),
            'terms_label':        _('I agree to the'),
            'terms_link_label':   _('Terms and Conditions'),
            # No free-item values here any more: a zero-price product never
            # reaches this template, it is redirected to its own page where
            # Book completes the booking. Passing them would only invite a
            # second checkout path to grow back.
            'use_online_payment': use_online,
        })

    @http.route('/my/checkout/<int:order_id>/sign', type='http', auth='user',
                website=True, sitemap=False, methods=['GET'])
    def checkout_sign(self, order_id, **kw):
        """Step 3 of 3. Signature capture; confirming completes the purchase."""
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        order = self._own_draft_order(order_id)
        if not order:
            return request.redirect('/my/packages')

        _ = request.env._
        partner = request.env.user.partner_id
        line = order.order_line[:1]
        product = line.product_id.product_tmpl_id if line else None
        method = order.fitness_payment_method

        method_label = self._payment_method_label(method)
        summary = _('%(product)s · %(price)s · paid by %(method)s') % {
            'product': product.name if product else order.name,
            'price':   self._format_price(order.amount_total, order.currency_id),
            'method':  method_label,
        }

        full_name = partner.name or ''
        return request.render('fitness_portal.portal_checkout_sign', {
            'order':                order,
            'product':              product,
            'step':                 'sign',
            'method_label':         method_label,
            'summary':              summary,
            'sign_default':         partner.name or '',
            'back_url':             f'/my/packages/{product.id}/checkout' if product else '/my/packages',
            'error_msg':            kw.get('error') or None,
            'student_name':         full_name.split()[0] if full_name else '',
            'label_draw_signature': _('Draw your signature'),
            'label_your_full_name': _('Your full name'),
            'label_sign_here':      _('Sign here'),
        })

    @http.route('/my/checkout/<int:order_id>/complete', type='http', auth='user',
                website=True, sitemap=False, methods=['POST'])
    def checkout_complete(self, order_id, signature=None, signed_by=None, **kw):
        """Stores the signature on the existing sale.order signature fields and
        runs the standard confirmation — the same write + action_confirm() the
        stock portal signing route performs. No order logic is duplicated here."""
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        _ = request.env._
        order = self._own_draft_order(order_id)
        if not order:
            return request.redirect('/my/packages')

        if not signature:
            qs = urlencode({'error': _('Please sign in the box before completing your purchase.')})
            return request.redirect(f'/my/checkout/{order_id}/sign?{qs}')

        try:
            base64.b64decode(signature, validate=True)
        except (binascii.Error, ValueError):
            qs = urlencode({'error': _('The signature could not be read. Please try again.')})
            return request.redirect(f'/my/checkout/{order_id}/sign?{qs}')

        # A signature is not a payment.
        #
        # PAYMENT_METHODS are the two the studio settles by hand (Bizum, bank
        # transfer); for those, signing really is all the portal can ask for and
        # the manager's "needs invoicing" notification is what chases the money.
        # Anything else was routed to Stripe, and confirming it on a signature
        # alone hands out credits for free: this route is reachable directly, so
        # a student who opened the pay page could simply visit the signature step
        # instead. Verified: order S00195 confirmed with 10 credits and zero
        # payment transactions before this check existed.
        # An order that costs nothing has nothing to pay, so requiring a
        # successful transaction would make a free trial unconfirmable. The
        # test is the order's own total, computed server-side, not the method
        # recorded on it - a student cannot talk their way past it by asking
        # for method=free on something that costs money.
        #
        # It does have to carry the once-per-student rule too. A draft
        # abandoned before the first free trial was claimed is still reachable
        # at the signature step afterwards, and confirming it there would hand
        # out a second one.
        if self._order_is_free(order):
            line = order.order_line[:1]
            product = line.product_id.product_tmpl_id if line else None
            if product and self._free_already_claimed(order.partner_id, product):
                qs = urlencode({'error': _(
                    'You have already used this free trial. '
                    'It is available once per student.'
                )})
                return request.redirect(f'/my/packages?{qs}')
        elif order.fitness_payment_method not in PAYMENT_METHODS:
            paid_tx = order.sudo().transaction_ids.filtered(
                lambda t: t.state == 'done'
            )
            if not paid_tx:
                _logger.warning(
                    "Blocked unpaid confirmation: order %s (method=%s) reached "
                    "the signature step with no successful transaction.",
                    order.name, order.fitness_payment_method or 'unset',
                )
                qs = urlencode({'error': _(
                    'This order has not been paid yet. Please complete the '
                    'payment before confirming your purchase.'
                )})
                return request.redirect(f'/my/packages/pay/{order.id}?{qs}')

        try:
            order.sudo().write({
                'signature': signature,
                'signed_by': signed_by or request.env.user.partner_id.name,
                'signed_on': fields.Datetime.now(),
            })
            order.sudo().action_confirm()
        except (UserError, ValidationError) as exc:
            qs = urlencode({'error': str(exc)})
            return request.redirect(f'/my/checkout/{order_id}/sign?{qs}')

        self._notify_admins_of_purchase(order)

        # A Clase Fija membership books nothing until a day is chosen, so the
        # purchase is not really finished here. Asking straight away is the
        # one moment she is certain to be looking; Home keeps asking if she
        # closes the app first.
        if self._clase_fija_subs_needing_slots(order.partner_id):
            return request.redirect('/my/fixed-class')
        return request.redirect('/my/packages?bought=1')

    @staticmethod
    def _notify_admins_of_cash_request(order):
        """Tell the studio somebody intends to pay at the desk.

        Without this the request sits on a list nobody has been given a
        reason to open, and the first the studio hears of it is the student
        standing in front of them saying she already ordered. Each manager is
        told in her own language, the same way a purchase is announced.
        """
        managers = request.env['res.users'].sudo().search([
            ('group_ids', 'in', [
                request.env.ref('fitness_core.group_fitness_manager').id]),
        ])
        if not managers:
            return
        Notif = request.env['fitness.notification'].sudo()
        line = order.order_line[:1]
        for manager in managers:
            mlang = recipient_lang(request.env, manager)
            product_name = (line.product_id.with_context(lang=mlang).display_name
                            if line else order.name)
            translate = request.env(context=dict(request.env.context,
                                                 lang=mlang))._
            Notif._create_for_user(
                manager.id,
                'cash_requested',
                translate('Cash request: %(student)s',
                          student=order.partner_id.name or ''),
                translate(
                    '%(student)s wants to pay for %(product)s in cash at the '
                    'studio. Nothing is active until you approve it.',
                    student=order.partner_id.name or '',
                    product=product_name),
                action_url='/odoo/action-fitness_portal.action_fitness_cash_requests',
            )

    @staticmethod
    def _notify_admins_of_purchase(order):
        """Tell the studio a portal purchase happened.

        Until now this was silent: the order was confirmed and credits were
        granted with nothing prompting anyone to invoice or chase payment.
        """
        managers = request.env['res.users'].sudo().search([
            ('group_ids', 'in', [request.env.ref('fitness_core.group_fitness_manager').id]),
        ])
        if not managers:
            return
        Notif = request.env['fitness.notification'].sudo()
        line = order.order_line[:1]
        for manager in managers:
            mlang = recipient_lang(request.env, manager)
            product_name = (line.product_id.with_context(lang=mlang).display_name
                            if line else order.name)
            translate = request.env(context=dict(request.env.context,
                                                 lang=mlang))._
            # The raw selection label came through in English inside an
            # otherwise-translated message. Translate it in the recipient's
            # language like everything else. "Bizum" is a Spanish payment
            # brand and stays "Bizum" in all three languages — it goes
            # through _() anyway so it is never hard-coded.
            if order.fitness_payment_method == 'transfer':
                method_label = translate('Bank Transfer')
            elif order.fitness_payment_method == 'bizum':
                method_label = translate('Bizum')
            else:
                method_label = translate('Not selected')

            title = translate('New purchase: %(product)s') % {'product': product_name}
            body = translate('%(customer)s bought %(product)s for %(amount)s. Payment method: %(method)s. Order %(order)s needs invoicing.') % {
                'customer': order.partner_id.name,
                'product': product_name,
                'amount': '%.2f %s' % (order.amount_total,
                                       order.currency_id.symbol or ''),
                'method': method_label,
                'order': order.name,
            }
            Notif._create_for_user(manager.id, 'purchase_completed', title, body)

    # ══════════════════════════════════════════════════════════
    #  NEWS DETAIL
    # ══════════════════════════════════════════════════════════

    @http.route('/my/news', type='http', auth='user', website=True, sitemap=False)
    def news_list(self, **kw):
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')
        posts = request.env['fitness.news.post'].sudo().search(
            [('active', '=', True)],
            order='sequence asc, publish_date desc, id desc',
        )
        return request.render('fitness_portal.portal_news_list', {'posts': posts})

    # ══════════════════════════════════════════════════════════
    #  REFORMER TRIAL — the portal's own intake
    # ══════════════════════════════════════════════════════════
    #
    # auth='user'. The public /trial page exists for website visitors who have
    # no account; sending a logged-in student there gave them the login layout
    # and a "log in" link, and dropped them out of the portal entirely on
    # submit, with the confirmation shown on a page that has no way back.

    TRIAL_OPEN_STATES = ('pending', 'contacted')

    def _pending_trial_request(self, partner, discipline=None):
        """This student's trial request that the studio has not closed yet.

        Pending or contacted, not scheduled or declined: those are finished,
        and a student whose trial has been and gone may ask for another.

        Narrowing to one discipline is still possible and nothing asks for it
        now. The shop used to, on the reasoning that a Barre request says
        nothing about the Reformer card - but the form behind both cards
        refuses per student, so the Reformer card was opening a form that
        would not take the answer. A card that leads somewhere the student
        cannot finish is worse than one that says why.
        """
        # The model owns the question now, so the trial form and this page
        # cannot drift apart on what counts as still open.
        return request.env['fitness.trial.request'].sudo()._open_request_for(
            partner, discipline)

    @http.route('/my/news/<int:post_id>', type='http', auth='user',
                website=True, sitemap=False)
    def news_detail(self, post_id, back=None, **kw):
        # A post is reachable from Home and from the News list, so a fixed
        # back link always sent half its readers to the wrong page. The page
        # that linked here says where it linked from; anything unexpected
        # falls back to Home, and never off-site on our say-so.
        post = request.env['fitness.news.post'].sudo().search([
            ('id', '=', post_id), ('active', '=', True),
        ], limit=1)
        if not post:
            return request.not_found()
        back_url = back if (back or '').startswith('/my/') else '/my/home'
        return request.render('fitness_portal.portal_news_detail', {
            'post':     post,
            'back_url': back_url,
        })

    # ══════════════════════════════════════════════════════════
    #  TERMS AND CONDITIONS
    # ══════════════════════════════════════════════════════════

    @http.route('/my/terms', type='http', auth='user', website=True, sitemap=False)
    def terms_and_conditions(self, back=None, **kw):
        # `back` lets the payment step send the student straight back to where
        # they were; anything unexpected falls back to the Packages tab.
        back_url = back if (back or '').startswith('/my/') else '/my/packages'
        partner = request.env.user.partner_id
        full_name = partner.name or ''
        return request.render('fitness_portal.portal_terms', {
            'back_url':     back_url,
            'student_name': full_name.split()[0] if full_name else '',
        })

    # ══════════════════════════════════════════════════════════
    #  ACTIVE ORDERS
    # ══════════════════════════════════════════════════════════

    @http.route('/my/orders/active', type='http', auth='user', website=True, sitemap=False)
    def active_orders(self, show=None, **kw):
        """Orders view with two tabs: Active (unsettled) and All.
        ?show=all switches to the All tab which includes fully-invoiced orders."""
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        _ = request.env._
        show_all = (show == 'all')
        partner = request.env.user.partner_id

        domain = [('partner_id', '=', partner.id), ('state', 'in', ('draft', 'sent', 'sale'))]
        orders = request.env['sale.order'].search(domain, order='date_order desc')

        if not show_all:
            orders = orders.filtered(lambda o: o.invoice_status != 'invoiced')

        rows = []
        for order in orders:
            if order.state in ('draft', 'sent'):
                status = _('Awaiting signature')
                badge = 'pending'
            elif order.invoice_status == 'invoiced':
                status = _('Invoiced')
                badge = 'success'
            else:
                status = _('Awaiting invoice')
                badge = 'sage'
            first_line = order.order_line.filtered(lambda l: l.product_id)[:1]
            plan_name = first_line.product_id.name if first_line else order.name
            rows.append({
                'order':     order,
                'status':    status,
                'badge':     badge,
                'amount':    self._format_price(order.amount_total, order.currency_id),
                'plan_name': plan_name,
            })

        full_name = partner.name or ''
        empty_msg = (_('No orders found.') if show_all
                     else _('You have no active orders. Everything is settled.'))
        return request.render('fitness_portal.portal_active_orders', {
            'rows':         rows,
            'show_all':     show_all,
            'empty_msg':    empty_msg,
            'student_name': full_name.split()[0] if full_name else '',
            'tab_active':   _('Active'),
            'tab_all':      _('All'),
        })

    # ══════════════════════════════════════════════════════════
    #  ORDER DETAIL  (/my/orders/<id>/view)  — mobile override
    # NOTE: Route activates on next service restart after module upgrade.
    #       Until restart, /my/orders/<id> shows the standard Odoo order page.
    # ══════════════════════════════════════════════════════════

    @http.route('/my/orders/<int:order_id>/view', type='http', auth='user',
                website=True, sitemap=False)
    def order_detail(self, order_id, **kw):
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        partner = request.env.user.partner_id
        order = request.env['sale.order'].sudo().browse(order_id)

        if not order.exists() or order.partner_id.id != partner.id:
            return request.redirect('/my/orders/active')

        _ = request.env._
        full_name = partner.name or ''
        return request.render('fitness_portal.portal_order_detail', {
            'sale_order':      order,
            'student_name':    full_name.split()[0] if full_name else '',
            'lbl_date':        _('Date'),
            'lbl_status':      _('Status'),
            'lbl_order_total': _('Order total'),
        })

    # ══════════════════════════════════════════════════════════
    #  Fixed class slot picker (/my/fixed-class)
    #
    #  A Clase Fija membership reserves the same class every week, but
    #  buying one does not say which. Until a slot is chosen the member has
    #  paid for a membership that books her nothing, and nothing on the page
    #  says so - which is why the prompt follows her from checkout to Home
    #  until it is answered rather than being a page she has to find.
    #
    #  She picks a day and time, not a class. The timetable runs exactly one
    #  class type per weekday and hour, so "Wednesday 18:00" already names
    #  one class; offering the class as a second question would be asking
    #  something with a single possible answer. Verified against production:
    #  no weekday+time runs two class types, and no series mixes them.
    # ══════════════════════════════════════════════════════════

    def _clase_fija_subs_needing_slots(self, partner):
        """Running Clase Fija subscriptions with fewer slots than they allow.

        The rule itself lives on sale.order now, because the studio needed to
        be told the same thing in the back office and two copies of a rule
        like this drift. This is the member's side of the same question; the
        manager's warning asks it through the same method, so the prompt she
        sees and the warning the studio sees cannot disagree.
        """
        return request.env['sale.order'].sudo().fitness_subs_needing_fixed_slots(
            partner)

    @staticmethod
    def _weekday_name(local_dt, lang_code):
        """The weekday, spelled in the language the member is reading.

        Babel carries the locale's own day names; strftime does not, and would
        put "Wednesday" on an otherwise Spanish page. Falls back to the English
        name rather than failing the page if babel is unavailable.
        """
        if _BABEL_OK:
            try:
                return _babel_format_date(local_dt.date(), format='EEEE',
                                          locale=lang_code).capitalize()
            except Exception:
                pass
        return local_dt.strftime('%A')

    def _fixed_slot_options(self, sub):
        """Every weekly slot this member could reserve, and whether she can.

        Built from fitness.class.schedule rather than from the generated
        classes: a slot the studio has closed is archived there, so closures
        are respected, and the list does not empty out if class generation
        falls behind. Same reasoning as the trial form's _live_schedule.

        A slot is only offered when every occurrence left in this billing
        period has room. Auto-placement books the whole period at once and
        refuses the lot if any single class is full, so offering a slot that
        is full on one week would hand the member an admin's error message
        mid-signup. It would also not be a fixed class in any meaningful
        sense: one she cannot actually have every week is not her slot.
        """
        product = sub.fitness_subscription_product_id
        discipline = product.fitness_class_type
        session = product.fitness_session_type or 'group'
        domain = [
            ('active', '=', True),
            ('class_type_id.session_type', '=', session),
        ]
        # 'any' is a real plan value meaning both studios; it must not be
        # written into the domain as a classroom_type nothing matches.
        if discipline and discipline != 'any':
            domain.append(('class_type_id.classroom_type', '=', discipline))
        schedules = request.env['fitness.class.schedule'].sudo().search(domain)

        period_start, period_end = sub._fitness_billing_period()
        period_start_dt = _dt_cls.combine(period_start, _dt_cls.min.time())
        period_end_dt = _dt_cls.combine(period_end, _dt_cls.min.time())
        now = fields.Datetime.now()
        lang_code = (request.lang.code if request.lang else None) or studio_lang(request.env)
        taken = sub.fitness_clase_fija_ids.filtered('active').mapped(
            'calendar_event_id.recurrence_id').ids
        Event = request.env['calendar.event'].sudo()
        tz = self._user_tz()
        options = []

        for sched in schedules:
            recurrence = sched.recurrence_id
            if not recurrence or recurrence.id in taken:
                continue
            # The anchor is any occurrence of the series; placement re-derives
            # the rest from recurrence_id. The next upcoming one is used so a
            # member choosing today is anchored to a class that still exists.
            anchor = Event.search([
                ('is_fitness_class', '=', True),
                ('recurrence_id', '=', recurrence.id),
                ('class_state', '!=', 'cancelled'),
                ('start', '>=', fields.Datetime.to_string(now)),
            ], order='start asc', limit=1)
            if not anchor:
                continue
            occurrences = Event.search([
                ('is_fitness_class', '=', True),
                ('recurrence_id', '=', recurrence.id),
                ('class_state', '!=', 'cancelled'),
                ('start', '>=', fields.Datetime.to_string(period_start_dt)),
                ('start', '<', fields.Datetime.to_string(period_end_dt)),
            ], order='start asc')
            # Only the classes still to come, as placement books them: a
            # class that is already over is never booked for her, so its
            # being full once must not refuse her the hour, nor show her a
            # past date as the reason.
            occurrences = occurrences.filtered(lambda e: e.start > now)
            full = occurrences.filtered(
                lambda e: e.capacity and e.booked_seats >= e.capacity)
            local = pytz.utc.localize(anchor.start).astimezone(tz)
            options.append({
                'schedule_id': sched.id,
                'anchor_id':   anchor.id,
                # strftime('%A') answers in the server's locale, which is
                # English whatever the member is reading the page in. The whole
                # choice is a weekday, so an untranslated one would leave the
                # single most important word on the page in the wrong language.
                'weekday':     self._weekday_name(local, lang_code),
                'weekday_idx': local.weekday(),
                'time':        local.strftime('%H:%M'),
                'sort_key':    (local.weekday(), local.hour, local.minute),
                'class_name':  anchor.name,
                'available':   not full,
                # Spelled in her language: strftime gave "25 Oct" on a
                # Spanish page.
                'full_dates': [
                    studio_datetime(request.env, e.start, 'd MMM', lang_code)
                    for e in full
                ],
                'weeks': len(occurrences),
            })
        options.sort(key=lambda o: o['sort_key'])
        return options

    @staticmethod
    def _group_slots_by_day(options):
        """The same slots, gathered under one heading per weekday.

        Barre alone runs eight classes a day, five days a week: as a flat list
        that is forty rows to scroll on a phone, all of them beginning with a
        day she has already read. Grouped, she finds her day once and then
        picks a time. Built here rather than in QWeb so the template stays
        free of list handling, like the prompt splitting on Home.
        """
        days = []
        for opt in options:
            if not days or days[-1]['weekday'] != opt['weekday']:
                days.append({'weekday': opt['weekday'], 'rows': []})
            days[-1]['rows'].append(opt)
        return days

    @http.route('/my/fixed-class', type='http', auth='user',
                website=True, sitemap=False, methods=['GET'])
    def fixed_class_picker(self, **kw):
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        _ = request.env._
        partner = request.env.user.partner_id
        pending = self._clase_fija_subs_needing_slots(partner)
        if not pending:
            # Nothing to answer - either she never had a fixed-class plan or
            # every slot it sells is already chosen.
            return request.redirect('/my/subscription')

        sub = pending[0]
        product = sub.fitness_subscription_product_id
        allowance = sub.fitness_effective_weekly_allowance()
        chosen = len(sub.fitness_clase_fija_ids.filtered('active'))
        options = self._fixed_slot_options(sub)

        return request.render('fitness_portal.portal_fixed_class_picker', {
            'sub':          sub,
            'plan_name':    product.name,
            'days':         self._group_slots_by_day(options),
            'has_options':  any(o['available'] for o in options),
            'chosen':       chosen,
            'allowance':    allowance,
            'remaining':    allowance - chosen,
            'error_msg':    kw.get('error') or '',
            'back_url':     '/my/subscription',
            'lbl_heading':  _('Choose your weekly class'),
            'lbl_intro':    _(
                'Pick the day and time you want every week. We book it for '
                'you automatically, so you never have to reserve it yourself.'),
            'lbl_intro_more': _(
                'To change it later, message the studio and we will move you.'),
            'lbl_choose':   _('Choose this'),
            'lbl_full':     _('Not available every week'),
            'lbl_full_on':  _('Full on %s'),
            'lbl_none':     _(
                'There are no weekly slots open at the moment. Please message '
                'the studio and we will set your class up for you.'),
            'lbl_step':     _('Class %(n)s of %(total)s') % {
                'n': chosen + 1, 'total': allowance},
            'lbl_multi':    allowance > 1,
        })

    @http.route('/my/fixed-class/choose', type='http', auth='user',
                website=True, sitemap=False, methods=['POST'])
    def fixed_class_choose(self, **kw):
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        _ = request.env._
        partner = request.env.user.partner_id
        pending = self._clase_fija_subs_needing_slots(partner)
        if not pending:
            return request.redirect('/my/subscription')
        sub = pending[0]

        # Never trust the posted id: it is only honoured when it is one of the
        # slots actually offered to this member for this subscription, which
        # re-applies the discipline, session type and capacity rules server
        # side rather than taking the form's word for them.
        try:
            schedule_id = int(kw.get('schedule_id') or 0)
        except (TypeError, ValueError):
            schedule_id = 0
        offered = {o['schedule_id']: o for o in self._fixed_slot_options(sub)}
        option = offered.get(schedule_id)
        if not option or not option['available']:
            qs = urlencode({'error': _(
                'That class is no longer available. Please choose another.')})
            return request.redirect('/my/fixed-class?%s' % qs)

        try:
            request.env['fitness.clase.fija'].sudo().create({
                'subscription_id': sub.id,
                'calendar_event_id': option['anchor_id'],
            })
            sub.sudo()._auto_place_clase_fija()
        except (UserError, ValidationError) as exc:
            _logger.warning(
                "[CLASE FIJA] portal pick failed for %s on schedule %s: %s",
                sub.name, schedule_id, exc)
            qs = urlencode({'error': str(exc)})
            return request.redirect('/my/fixed-class?%s' % qs)

        _logger.info(
            "[CLASE FIJA] %s: %s chose %s %s from the portal",
            sub.name, partner.name, option['weekday'], option['time'])

        # A plan selling more than one fixed class sends her straight back for
        # the next one; the picker itself decides when there is nothing left
        # to ask.
        if self._clase_fija_subs_needing_slots(partner):
            return request.redirect('/my/fixed-class')
        return request.redirect('/my/subscription?slot_set=1')

    # ══════════════════════════════════════════════════════════
    #  Subscription page (/my/subscription)
    # ══════════════════════════════════════════════════════════

    @http.route('/my/subscription', type='http', auth='user', website=True, sitemap=False)
    def my_subscription(self, **kw):
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        _ = request.env._
        partner = request.env.user.partner_id
        today = studio_today()

        subs = request.env['sale.order'].sudo().search([
            ('partner_id', '=', partner.id),
            ('is_subscription', '=', True),
            ('subscription_state', '=', '3_progress'),
        ])

        sub_data = []
        for sub in subs:
            product = sub.fitness_subscription_product_id
            if not product:
                continue

            is_unlimited = bool(sub.fitness_is_unlimited)
            weekly_used = sub.fitness_weekly_used_count(today) if not is_unlimited else 0
            eff = sub.fitness_effective_weekly_allowance() if not is_unlimited else 0

            slots = []
            for slot in sub.fitness_clase_fija_ids.filtered('active'):
                ev = slot.calendar_event_id
                if ev and ev.start:
                    slots.append(slot.name)

            period_end_str = ''
            is_free = sub.sudo()._fitness_is_free_membership()
            if is_free:
                # Never billed: the card says when it ends, her last paid day.
                last = sub.sudo()._fitness_paid_up_to()
                if last:
                    period_end_str = studio_date(
                        request.env, last, 'd MMM y',
                        request.env.lang or studio_lang(request.env))
            elif sub.next_invoice_date:
                next_renewal = sub.next_invoice_date
                today_date = studio_today()
                # Advance stale dates forward — manual-payment studios don't
                # trigger the Odoo billing cron so next_invoice_date can lag.
                if next_renewal < today_date and sub.plan_id:
                    unit  = sub.plan_id.billing_period_unit   # 'month', 'week', 'year'
                    value = sub.plan_id.billing_period_value  # e.g. 1
                    delta = _relativedelta(**{unit + 's': value})
                    while next_renewal < today_date:
                        next_renewal = next_renewal + delta
                period_end_str = studio_date(
                    request.env, next_renewal, 'd MMM y',
                    request.env.lang or studio_lang(request.env))

            sub_data.append({
                'plan_name':        product.name,
                'is_unlimited':     is_unlimited,
                'weekly_allowance': eff,
                'weekly_used':      weekly_used,
                'floating_credits': sub.fitness_floating_credits,
                'period_end':       period_end_str,
                'is_free':          is_free,
                'is_clase_fija':    bool(sub.fitness_is_clase_fija),
                'slots':            slots,
            })

        full_name = partner.name or ''
        return request.render('fitness_portal.portal_subscription', {
            # Her weekly hour is now booked for the whole period -
            # the last step of buying a fixed class, and a moment she
            # will want telling about if any of it moves.
            'slot_set':     bool(kw.get('slot_set')),
            **self._notif_labels(),
            'sub_data':          sub_data,
            'has_sub':           bool(sub_data),
            'student_name':      full_name.split()[0] if full_name else '',
            'lbl_classes':       _('Classes'),
            'lbl_unlimited':     _('Unlimited'),
            'lbl_this_week':     _('This week'),
            'lbl_bonus_credits': _('Bonus credits'),
            'lbl_next_renewal':  _('Next renewal'),
            'lbl_valid_until':   _('Valid until'),
        })

    # ══════════════════════════════════════════════════════════
    #  Notifications API
    # ══════════════════════════════════════════════════════════

    @http.route('/my/notifications/count', type='http', auth='user',
                website=True, sitemap=False, methods=['GET'])
    def notifications_count(self, **kw):
        count = request.env['fitness.notification'].sudo().search_count([
            ('user_id', '=', request.env.user.id),
            ('is_read', '=', False),
        ])
        return request.make_response(
            json.dumps({'count': count}),
            headers=[('Content-Type', 'application/json')],
        )

    @http.route('/my/notifications', type='http', auth='user', website=True, sitemap=False)
    def notifications_page(self, **kw):
        """Full archive. Reading the page does NOT mark anything read.

        It used to mark everything read on load, and on a phone that made
        the bell destructive: below 600px the bell does not open a dropdown,
        it navigates here, so tapping it to see what had arrived cleared
        every unread notification at once with no way to review them. On a
        desktop the same student would have had them marked one at a time as
        she clicked them.

        Now both behave the same way - an item is read when she opens it -
        and "Mark all read" is the button above, where clearing everything is
        something she chose rather than something tapping the bell did to
        her."""
        _ = request.env._
        notifs = request.env['fitness.notification'].sudo().search(
            [('user_id', '=', request.env.user.id)]
        )
        now = fields.Datetime.now()
        # Capture unread state BEFORE writing so the template can show
        # which notifications are new during this visit.
        entries = [{
            'record':   n,
            'is_new':   not n.is_read,
            'time_ago': _time_ago(now - n.create_date, _),
        } for n in notifs]
        unread_count = sum(1 for e in entries if e['is_new'])

        partner = request.env.user.partner_id
        full_name = partner.name or ''
        is_student = request.env.user.has_group(STUDENT_GROUP)
        is_teacher = request.env.user.has_group('fitness_core.group_fitness_teacher')
        return request.render('fitness_portal.portal_notifications', {
            'entries':      entries,
            'unread':       unread_count,
            'is_student':   is_student,
            'is_teacher':   is_teacher,
            'show_shell':   is_student or is_teacher,
            'back_url':     '/my' if (is_student or is_teacher) else '/odoo',
            'empty_msg':    _('No notifications yet.'),
            'student_name': full_name.split()[0] if full_name else '',
            # What the permission button reports back. Written here rather than
            # in the script because a string in a .js file is never extracted,
            # and these are the sentences that tell somebody why their phone is
            # silent.
            'lbl_push_on':        _('Notifications are on for this device.'),
            'lbl_push_blocked':   _('Your phone is blocking notifications for this app. '
                                    'Turn them on in your phone settings for CoreLab, '
                                    'then reload this page.'),
            'lbl_push_dismissed': _('No answer given yet - tap again and choose Allow.'),
            # One line, not a card. This page is a list of what the studio has
            # already sent, so the person reading it is exactly the person who
            # would want to know the next one will not reach her phone - but
            # she came here to read, not to be sold a feature.
            'lbl_push_off_hint':  _('Notifications are off - you may miss a '
                                    'class change.'),
            'lbl_push_failed':    _('Could not register this device for notifications.'),
        })

    @http.route('/my/notifications/read-all', type='http', auth='user',
                website=True, sitemap=False, methods=['POST'])
    def notifications_read_all(self, **kw):
        request.env['fitness.notification'].sudo().search([
            ('user_id', '=', request.env.user.id), ('is_read', '=', False),
        ]).write({'is_read': True})
        return request.redirect('/my/notifications')

    @http.route('/my/notifications/data', type='http', auth='user',
                website=True, sitemap=False, methods=['GET'])
    def notifications_list(self, **kw):
        _ = request.env._
        notif_model = request.env['fitness.notification'].sudo()
        notifs = notif_model.search(
            [('user_id', '=', request.env.user.id), ('is_read', '=', False)], limit=20
        )
        now = fields.Datetime.now()
        result = []
        for n in notifs:
            time_ago = _time_ago(now - n.create_date, _)
            result.append({
                'id': n.id,
                'title': n.title,
                'body': n.body or '',
                'read': False,
                'time_ago': time_ago,
                'type': n.notification_type,
                # Sent and, until now, thrown away: the panel built every
                # row with the same class whatever this said.
                'is_schedule_change': n.is_schedule_change,
                'action_url': n.action_url or '',
            })
        return request.make_response(
            json.dumps({'notifications': result}),
            headers=[('Content-Type', 'application/json')],
        )

    @http.route('/my/notifications/mark_read', type='http', auth='user',
                website=True, sitemap=False, methods=['POST'], csrf=False)
    def notification_mark_read(self, notif_id=None, **kw):
        if notif_id:
            try:
                nid = int(notif_id)
                notif = request.env['fitness.notification'].sudo().search([
                    ('id', '=', nid), ('user_id', '=', request.env.user.id)
                ], limit=1)
                if notif:
                    notif.write({'is_read': True})
            except Exception:
                pass
        return request.make_response(
            json.dumps({'ok': True}),
            headers=[('Content-Type', 'application/json')],
        )

    # ══════════════════════════════════════════════════════════
    #  Profile photo upload
    # ══════════════════════════════════════════════════════════

    @http.route('/my/profile/edit', type='http', auth='user',
                website=True, sitemap=False)
    def profile_edit_page(self, back=None, **kw):
        """The page a student edits themselves on.

        This used to be a modal opened over whatever page you were on. On a
        phone that gives you no way back except a close button, and nothing to
        return to if you follow a link away and come back. A page has an
        address, a back arrow and the browser's own back button.

        Two entry points reach it - the pencil beside the greeting on the home
        page and the link under the photo on the profile page - and each says
        where it came from so Save and the back arrow both return there.
        """
        return request.render('fitness_portal.portal_profile_edit', {
            '_pe_partner': request.env.user.partner_id,
            '_pe_back': back if back in ('/my', '/my/home') else '/my',
        })

    @http.route('/my/profile/save', type='http', auth='user',
                website=True, sitemap=False, methods=['POST'])
    def save_profile_details(self, back=None, photo=None, **kw):
        """Save the handful of things a student tells us about themselves.

        Reached from two places - the pencil beside the greeting on the home
        page and the row on the profile page - which post the same form and
        say where to return to. One route rather than two so the two entry
        points cannot drift apart.

        Everything here is optional and free text. The only value checked is
        the time-of-day preference, because that one is a selection and a
        posted value outside it would raise on write; the rest is whatever the
        student typed, stripped and stored.
        """
        partner = request.env.user.partner_id
        allowed_prefs = {
            key for key, _label
            in request.env['res.partner']._fields['fitness_day_preference'].selection
        }
        pref = (kw.get('fitness_day_preference') or '').strip()

        # Only fields the form actually posted are written. The sheet posts
        # all of them every time, so clearing a box still clears the field -
        # but a submit that omits a field leaves it alone instead of wiping
        # something the student never saw.
        vals = {}
        if 'fitness_day_preference' in kw:
            vals['fitness_day_preference'] = pref if pref in allowed_prefs else False
        for field in ('fitness_music_interest', 'fitness_favourite_singer',
                      'fitness_emergency_contact',
                      # The mobile number is res.partner.phone; see the model
                      # for why there is no second number field.
                      'phone'):
            if field in kw:
                vals[field] = (kw.get(field) or '').strip()
        # The photo arrives on the same form, so one Save applies everything a
        # student changed rather than making them submit twice. An empty file
        # input posts an empty part; that must leave the existing photo alone
        # rather than clearing it.
        if photo is not None and hasattr(photo, 'read'):
            data = photo.read()
            if data:
                vals['image_1920'] = base64.b64encode(data).decode()

        # sudo: a portal user may not write to their own partner record, and
        # this writes nothing but the fields above on their own partner.
        if vals:
            partner.sudo().write(vals)

        target = back if back in ('/my', '/my/home') else '/my/home'
        return request.redirect('%s?profile_saved=1' % target)

    @http.route('/my/profile/upload-photo', type='http', auth='user',
                website=True, sitemap=False, methods=['POST'])
    def upload_profile_photo(self, photo=None, **kw):
        if photo and hasattr(photo, 'read'):
            data = photo.read()
            if data:
                try:
                    request.env.user.partner_id.sudo().write({
                        'image_1920': base64.b64encode(data).decode(),
                    })
                    return request.redirect('/my?photo_ok=1')
                except Exception:
                    pass
        return request.redirect('/my?photo_err=1')

    # ══════════════════════════════════════════════════════════
    #  Helpers
    # ══════════════════════════════════════════════════════════

    @staticmethod
    def _user_tz():
        """The studio's clock. Always, for everybody.

        This used to answer the student's own timezone, falling back to UTC.
        Both halves were wrong for a studio whose classes happen in one room in
        Madrid:

          - 23 of 34 active accounts carry no timezone at all, so they fell
            through to UTC and were shown every class two hours early. A 07:00
            class read as 05:00.
          - A handful carry a timezone set by whoever created the account
            rather than by the student. One real instructor was on
            Asia/Calcutta and saw every class three and a half hours late.

        A class at 07:00 in Madrid is at 07:00 for the person attending it, and
        a timetable that renders in the reader's timezone is only correct for
        readers who happen to be in Spain. /my/timetable already defaulted to
        the studio clock for exactly this reason; this brings the booking pages,
        the schedule and the history in line with it.
        """
        try:
            return pytz.timezone(STUDIO_TZ)
        except pytz.UnknownTimeZoneError:
            return pytz.UTC

    @staticmethod
    def _is_buyable(product):
        return bool(product.fitness_is_package or product.fitness_is_subscription_plan)

    def _taxed_price(self, prod, price, partner, price_includes_tax=False):
        """Return the taxable base and final total for a displayed price.

        The arithmetic lives on the product so the desk wizard reverses tax
        the same way this page does. A second copy is how a page and an order
        come to disagree - which is the fault this helper was written for.
        """
        return prod.fitness_taxed_price(price, partner, price_includes_tax)

    def _checkout_totals(self, product, partner, plan=None):
        """The numbers on the order summary, computed once.

        The template used to multiply by 1.21 itself. That was invisible at
        full price - 25.00 x 1.21 is exactly 30.25 - and wrong the moment a
        discount produced a half-cent: the page said 27.22 and Stripe asked
        for 27.23, because Odoo rounds the tax the way the order does and a
        printf in the template does not.

        So the tax comes from the product's own taxes through compute_all,
        which is the same call the sale order line makes. The page and the
        charge are then the same arithmetic rather than two that agree by
        luck.

        The same reasoning now covers the billing period and the registration
        fee: a quarterly membership is three months charged at once, and the
        fee is a second line. Both are folded in here, so the summary and the
        order are built from one calculation instead of the page adding up one
        set of numbers while _create_order writes another.
        """
        months = self._plan_months(plan) if plan else 1
        price = self._student_price(partner, product) * months
        subtotal, total = self._taxed_price(product, price, partner)

        matricula = self._matricula_due(partner, product, plan) if plan else \
            request.env['product.template'].browse()
        mat_subtotal = mat_total = 0.0
        if matricula:
            mat_subtotal, mat_total = self._taxed_price(
                matricula, matricula.fitness_effective_price(), partner,
                price_includes_tax=True)

        # The saving this student actually gets, not the one the product
        # advertises. They differ for a trial: the promo makes it free for
        # everybody, and _student_price then charges list price to somebody
        # who has already had theirs. Reading the product alone printed
        # "Gratis -12.00" above a total of 12.00 - the page telling her it
        # was free and the order charging her, which is the drift this
        # function exists to prevent.
        full = (product.list_price or 0.0) * months
        saving = max(full - price, 0.0)

        return {
            'co_full':     full,
            'co_discount': saving,
            'co_subtotal': subtotal + mat_subtotal,
            'co_tax':      (total - subtotal) + (mat_total - mat_subtotal),
            'co_total':    total + mat_total,
            'co_currency': product.currency_id.symbol or '€',
            'co_months':   months,
            'co_matricula':       matricula or None,
            'co_matricula_net':   mat_total,
            'co_matricula_total': mat_total,
        }

    # ── Membership billing plans and the registration fee ────────────────
    #
    # A membership is sold on a billing plan, and the plan decides two things
    # the student needs to see before they commit: what they pay now, and
    # whether the registration fee applies. Both are worked out here so the
    # page, the order and the charge come from one calculation.

    # Yearly is deliberately not offered. It exists in the database, but the
    # studio has never priced a year - 12x the monthly price is an assumption,
    # not a decision, and it would be a real charge. Add it here once there is
    # a price for it.
    MEMBERSHIP_PLAN_XMLIDS = (
        'sale_subscription.subscription_plan_month',
        'fitness_subscriptions.subscription_plan_quarter',
    )
    MATRICULA_WAIVED_FROM_MONTHS = 3

    @staticmethod
    def _plan_months(plan):
        """How many months one billing period covers.

        The rule lives on product.template so the desk wizard can reach it
        too; this stays as the name the rest of this controller already uses.
        """
        return request.env['product.template'].fitness_plan_months(plan)

    # ── The free trial: one per student, either discipline ───────────────
    #
    # The studio gives a student one free trial, not one of each. The old rule
    # was per product, so somebody could take the Barre trial free and then the
    # Reformer trial free as well. These two products are one entitlement.

    TRIAL_XMLIDS = ('fitness_packages.product_barre_trial',
                    'fitness_packages.product_reformer_trial')
    # Last day a new trial may be claimed. Read from a config parameter so the
    # studio can move or lift it without a deploy; the constant is only the
    # default. Claiming is what closes - a trial already claimed keeps its
    # credit and its ordinary validity, which is rule four: nothing special.
    def _trial_offer_end(self):
        return request.env['fitness.trial.request'].sudo()._trial_offer_end()

    def _trial_offer_open(self):
        """Is a new trial still claimable at all, by anybody?

        One question asked in one place, because it gates four different
        things - the browsing eligibility, the Book button on a class outside
        the window, the price on the shop card, and the trial page itself. If
        they disagreed, a student would be offered something the next screen
        refuses.

        It was asked in two. fitness_trials read the same parameter with no
        fallback while this carried a hardcoded TRIAL_OFFER_END_DEFAULT of
        '2026-09-30', so on any database where nobody had set the parameter
        the shop said closed and the trial form said open. Now both ask
        fitness.trial.request, which this module already depends on, and the
        answer cannot differ because there is only one of it.
        """
        return request.env['fitness.trial.request'].sudo()._trial_offer_open()

    def _trial_products(self):
        out = request.env['product.template'].sudo().browse()
        for xmlid in self.TRIAL_XMLIDS:
            p = request.env.ref(xmlid, raise_if_not_found=False)
            if p:
                out |= p.sudo()
        return out

    def _is_trial_product(self, product):
        return product.id in self._trial_products().ids

    def _trial_taken(self, partner, product):
        """Has she already had THIS trial class, free or paid?

        Delegated to the model so the shop card, the product page, the
        checkout route and the app's trial form all ask one implementation.
        The app now refuses a spent student's submission and sends her to
        whichever trial she has not had, which is the same question this
        asks - and two copies of it would eventually disagree about the same
        student on two screens.
        """
        return request.env['fitness.trial.request'].sudo()._trial_taken(
            partner, product)

    def _hidden_from_shop(self, partner, product):
        """Is this product not to be shown to this student at all?

        The two trial products are the studio's only single-class products -
        "Barre Single Class" and "Reformer Single" are archived on purpose.

        A trial card goes only once that class has actually been taken.
        Hiding both the moment the free entitlement was spent was the rule
        until a student who had done her free Reformer wrote in asking why
        she could no longer book a trial: she had never done Barre, the
        studio sells it at 12 EUR, and the shop was quietly refusing to take
        her money. The free one is still one per student, either discipline;
        what remains on sale afterwards is the class she has not had.

        Reformer done -> Barre still buyable at its own price.
        Both done -> neither comes back, and packs, memberships and the
        private and duo classes are what is left.
        """
        if not self._is_trial_product(product):
            return False
        return self._trial_taken(partner, product)

    @staticmethod
    def _pending_cash_product_ids(partner):
        """Templates this student is already waiting to pay for in cash.

        Read off the draft orders themselves rather than held as a flag, for
        the same reason the trial entitlement is: the order is the fact, and
        a flag beside it is a second copy that can disagree with it.
        """
        if not partner:
            return frozenset()
        lines = request.env['sale.order.line'].sudo().search([
            ('order_id.partner_id', '=', partner.id),
            ('order_id.fitness_cash_pending', '=', True),
        ])
        return frozenset(lines.mapped('product_id.product_tmpl_id').ids)

    @staticmethod
    def _pending_online_product_ids(partner):
        """Templates on an order of hers whose card or Bizum payment is
        still with the bank: pending, or authorized and not yet captured.

        A transfer is not here: that order is confirmed at checkout and the
        plan already shows as Active. Nor is a draft transaction - one is
        left behind by every payment form she opened and closed, and
        counting it would hide Renew from her for good.
        """
        if not partner:
            return frozenset()
        txs = request.env['payment.transaction'].sudo().search([
            ('partner_id', '=', partner.id),
            ('state', 'in', ('pending', 'authorized')),
        ])
        orders = txs.sale_order_ids.filtered(
            lambda o: o.state in ('draft', 'sent') and o.partner_id == partner)
        return frozenset(orders.order_line.product_id.product_tmpl_id.ids)

    def _trial_entitlement_used(self, partner):
        """Has this student already had their one free trial?

        Asked of fitness.trial.request._free_trial_used, where this rule now
        lives unchanged, so the app, Record a walk-in and approval cannot
        come to disagree about the same student.
        """
        return request.env['fitness.trial.request'].sudo()._free_trial_used(
            partner)

    def _free_trial_allowed(self, partner, product):
        """May she be offered a new free trial of this product, today?

        The studio's one trial rule, written once on the model: her free
        trial unused, this discipline's trial not had, the offer open.
        """
        return not request.env['fitness.trial.request'].sudo(
            )._free_trial_refusal(partner, product)

    def _trial_spent_note(self, partner):
        """What to tell a student on the Classes tab once her trial is spent.

        The tab has had its ordinary cards removed, so something has to say
        why. What to say depends on what she actually holds now, which the
        first version of this note never asked: it told every student who had
        ever taken a trial to "choose a pack, a membership or a class", and on
        the production restore 14 of the 19 such students were already holding
        live credit. Being told to buy the thing you have just bought reads as
        the shop not knowing who you are.

        Three cases, in the order they are decided:

        1. She can book something right now - the first pool with anything
           left in it. Point her at the timetable, not the shop.
        2. She holds a membership whose weekly slots are used up and nothing
           else. Neither "buy something" nor "go book" is true; say what is.
        3. She holds nothing. The original note is correct for her.

        Pool order matters in case 1. _fitness_credit_pools puts the
        membership's weekly slots first because they reset soonest, so a
        member who has used this week's slots but still holds a pack would be
        told "0 slots left this week" if this took pools[0] blindly - while a
        perfectly bookable pack sat underneath it. It takes the first pool
        with remaining > 0 instead.

        The sentence naming the number comes from the pool's own
        credits_available_text rather than being built here. That text is
        already per-discipline and already singular/plural correct in all
        three languages, and res_partner carries a long comment about why
        splicing a count into a phrase had to be abandoned. A second
        implementation here would reintroduce exactly that bug.
        """
        _ = request.env._
        pools = self._credit_pools(partner.id) if partner else []
        if not pools:
            return None

        bookable = next((p for p in pools if (p.get('remaining') or 0) > 0), None)
        if bookable and bookable.get('session_type') == 'private':
            return _('%(credits)s. Private classes are arranged by the studio. '
                     'The studio will contact you.') % {
                'credits': (bookable.get('credits_available_text')
                            or bookable.get('label') or ''),
            }
        if bookable:
            return _('%(credits)s. Book a class from your schedule.') % {
                'credits': (bookable.get('credits_available_text')
                            or bookable.get('label') or ''),
            }

        # Only the membership pool can be empty and still present; package
        # lines are filtered on fitness_remaining_classes > 0 before they
        # ever become a pool.
        return _("You have used this week's classes. Your membership opens "
                 "new slots next week.")

    def _unused_trial_credit(self, partner):
        """An unspent trial credit, if the student is holding one.

        Read from the credit itself rather than from how the student arrived.
        The prompt used to ride on a ?trial=1 in the URL, so it vanished the
        moment they navigated or reopened the app - which is exactly when
        somebody who has just taken a trial needs telling what to do with it.
        """
        trials = self._trial_products()
        if not trials or not partner:
            return request.env['sale.order.line'].sudo().browse()
        # The shared spendable rule, narrowed to the trial products.
        SOL = request.env['sale.order.line'].sudo()
        return SOL.search(
            SOL._fitness_spendable_domain(partner=partner)
            + [('product_id', 'in', trials.mapped('product_variant_ids').ids)],
            limit=1)

    def _matricula_product(self):
        product = request.env.ref('fitness_subscriptions.product_matricula',
                                  raise_if_not_found=False)
        return product.sudo() if product else product

    def _registration_fee_amount(self):
        """The registration fee as the Memberships card writes it: "39 €".

        The one place the card gets the amount, for the registration line
        and the 30-day sentence alike, so the two can never quote different
        prices or write the same price two ways. The price is the one the
        checkout charges (fitness_effective_price); the format is the
        studio's in every language - the number, a space, the symbol -
        with no decimals for whole euros and the language's own decimal
        mark otherwise ("39,50 €" in es/ca, "39.50 €" in English).
        Empty when there is no active registration product: there is no
        fee to quote, and neither line is shown.
        """
        product = self._matricula_product()
        if not product or not product.active:
            return ''
        price = product.fitness_effective_price()
        if float(price).is_integer():
            amount = '%d' % price
        else:
            lang = request.env['res.lang']._lang_get(request.env.lang or 'en_US')
            amount = lang.format('%.2f', price) if lang else '%.2f' % price
        symbol = (product.currency_id or request.env.company.currency_id).symbol or '€'
        return '%s %s' % (amount, symbol)

    def _registration_label(self):
        """The registration line on the Memberships tab, at today's price.

        It used to be typed into the template as "Registration €39", so a
        change of the fee's price in the app never reached the page. The
        amount is _registration_fee_amount(), shared with the 30-day
        sentence below it; empty when there is no active registration
        product, and the line is then not shown.
        """
        price = self._registration_fee_amount()
        if not price:
            return ''
        return request.env._(
            "Registration %(price)s — free with a 3-month membership or longer",
            price=price)

    @staticmethod
    def _has_paid_membership_before(partner):
        """Has this student ever held a membership?

        Read from what actually happened rather than a flag somebody has to
        remember to set: any confirmed order carrying a subscription plan
        counts, whether it was made in the portal, the back office or an
        import. Drafts do not - the checkout reuses them, so an abandoned
        attempt must not make a first membership look like a second and skip
        the fee. The order being built right now is still draft when this is
        asked, which is what stops it excluding itself.
        """
        return request.env['product.template'].fitness_has_paid_membership_before(
            partner)

    def _matricula_due(self, partner, product, plan):
        """The registration fee product when it should be charged, else empty.

        Two conditions, both the studio's: it is a student's first membership,
        and the commitment is shorter than three months. Committing to three
        months or more waives it.
        """
        return product.sudo().fitness_matricula_due(partner, plan)

    def _membership_plans(self, product):
        """The billing plans a student may choose for this membership.

        The product's own plan is always included even if it is not one of the
        offered set, so a membership configured for something unusual in the
        back office still checks out on the plan it was configured with.

        Read as sudo throughout: sale.subscription.plan is a Sales model that
        portal users have no access to, and the student is being shown the
        studio's price list, not their own records.
        """
        plans = request.env['sale.subscription.plan'].sudo().browse()
        for xmlid in self.MEMBERSHIP_PLAN_XMLIDS:
            plan = request.env.ref(xmlid, raise_if_not_found=False)
            if plan:
                plan = plan.sudo()
                if plan.active:
                    plans |= plan
        own = product.sudo().fitness_subscription_plan_id
        if own and own.sudo().active:
            plans |= own.sudo()
        return plans.sorted(lambda p: (p.sequence, p.id))

    @staticmethod
    def _cadence_noun(months):
        """One word for how often a plan bills, for building a phrase with."""
        _ = request.env._
        if months == 1:
            return _('monthly')
        if months == 3:
            return _('quarterly')
        if months == 12:
            return _('yearly')
        return _('every %s months') % months

    def _plan_cadence_label(self, product):
        """How this membership can be paid for, in one short phrase.

        The shop card and the product page both said "Monthly plan" for every
        membership, hardcoded, and had done since before a second plan
        existed. Quarterly has been sellable since the plan selector shipped,
        but the selector lives on the checkout - two taps past the shop - so
        a student browsing memberships was told in plain language that monthly
        was the only way to pay, and a member who had been promised three
        months up front could not find it. Read the plans actually on offer
        instead, so the shop stops contradicting the checkout.

        Whole phrases rather than a word joined to a translated "or" wherever
        the case is one that really occurs: the conjunction and the order
        differ by language, and a lone fragment gives a translator nothing to
        work from. The generic branch is for plan sets the studio has not
        priced yet, and is there so an unusual product degrades to something
        readable rather than to "Monthly plan" again.
        """
        _ = request.env._
        months = sorted({self._plan_months(p)
                         for p in self._membership_plans(product)})
        if not months:
            return ''
        if months == [1]:
            return _('Monthly plan')
        if months == [3]:
            return _('Quarterly plan')
        if months == [1, 3]:
            return _('Monthly or quarterly')
        nouns = [self._cadence_noun(m) for m in months]
        phrase = _('%(options)s or %(last)s') % {
            'options': ', '.join(nouns[:-1]),
            'last': nouns[-1],
        }
        # Not str.capitalize(), which would lowercase everything after the
        # first letter and flatten any word a language capitalises itself.
        return phrase[:1].upper() + phrase[1:]

    def _plan_options(self, product, partner, selected_plan):
        """What the plan selector renders, priced.

        Each option carries its own total, because the whole point of showing
        the choice is that the student can see what three months up front
        actually costs and what it saves them. The numbers come from the same
        helper the order summary uses, so the option they pick and the total
        they are then charged cannot disagree.
        """
        _ = request.env._
        options = []
        for plan in self._membership_plans(product):
            months = self._plan_months(plan)
            totals = self._checkout_totals(product, partner, plan)
            matricula = self._matricula_due(partner, product, plan)
            waived = (not matricula
                      and months >= self.MATRICULA_WAIVED_FROM_MONTHS
                      and not self._has_paid_membership_before(partner))
            if months == 1:
                cadence = _('Billed monthly')
            elif months % 12 == 0 and months >= 12:
                cadence = _('Billed yearly')
            else:
                cadence = _('Billed every %s months') % months
            options.append({
                'id':        plan.id,
                'name':      plan.name,
                'months':    months,
                'cadence':   cadence,
                'per_month': _('%(price)s per month') % {
                    'price': self._format_price(
                        product.fitness_effective_price(), product.currency_id)},
                'total':     totals['co_total'],
                'total_str': self._format_price(totals['co_total'],
                                                product.currency_id),
                'waives_matricula': waived,
                'selected':  plan.id == selected_plan.id if selected_plan else False,
            })
        return options

    def _selected_plan(self, product, plan_id):
        """The plan this checkout is for, never taken on trust from the form.

        A posted id is only honoured when it is one of the plans actually
        offered for this membership. Anything else - a stale form, a typed id,
        a plan that was withdrawn - falls back to the product's own plan
        rather than billing the student on something nobody offered them.
        """
        if not product.fitness_is_subscription_plan:
            return request.env['sale.subscription.plan'].sudo().browse()
        offered = self._membership_plans(product)
        try:
            wanted = int(plan_id or 0)
        except (TypeError, ValueError):
            wanted = 0
        if wanted:
            match = offered.filtered(lambda p: p.id == wanted)
            if match:
                return match[:1]
            _logger.info('[CHECKOUT] Plan %s is not offered for %s; using the '
                         'product default.', wanted, product.display_name)
        default = product.sudo().fitness_subscription_plan_id
        if default and default.sudo() in offered:
            return default.sudo()
        return offered[:1]

    def _student_price(self, partner, product):
        """What this student pays for this product today.

        Every other price on the shop is a property of the product alone.
        The trial is the exception: it is free once per student and an
        ordinary paid class afterwards, so this one price has to know who is
        asking. Asking the product would answer "free" forever, which is how
        a spent trial kept offering itself.
        """
        if self._is_trial_product(product) and not self._trial_offer_open():
            # The offer is over. It is an ordinary class at its ordinary price
            # for everybody now, claimed or not.
            return product.list_price or 0.0
        if (partner and self._is_trial_product(product)
                and self._trial_entitlement_used(partner)):
            return product.list_price or 0.0
        return product.fitness_effective_price()

    def _is_free_for(self, partner, product):
        """Does this cost this student nothing today?

        Asks the product for its effective price, then lets the student
        override it - a promotion, Free or 100% off, is what decides for
        everyone else. The card, the booking route and the checkout all read
        this one answer, so a spent trial is refused by the route for the
        same reason the card stopped offering it.
        """
        rounding = (product.currency_id.rounding
                    or request.env.company.currency_id.rounding or 0.01)
        return float_is_zero(self._student_price(partner, product),
                             precision_rounding=rounding)

    @staticmethod
    def _order_is_free(order):
        rounding = (order.currency_id.rounding
                    or request.env.company.currency_id.rounding or 0.01)
        return float_is_zero(order.amount_total or 0.0, precision_rounding=rounding)

    @staticmethod
    def _free_already_claimed(partner, product):
        """Has this student already taken this free item once?

        The rule the studio asked for is one free trial per student, and it is
        enforced on what actually happened rather than on a flag somebody has
        to remember to set: any *confirmed* order of this product that cost
        nothing counts, however it was created - portal, back office or import.

        Confirmed, not merely existing. A draft is an abandoned attempt: the
        checkout reuses drafts, so counting them would let one abandoned
        checkout block that student's first free trial for ever. The order
        being confirmed right now is still draft when this is asked, which is
        also what keeps it from refusing itself.

        Scoped to this product, which is how the rule was specified ("a free
        priced booking of that trial type"). If the studio ever runs two free
        trials at once and means one free trial in total, this is the single
        place that changes.
        """
        variant_ids = product.product_variant_ids.ids
        if not variant_ids:
            return False
        rounding = request.env.company.currency_id.rounding or 0.01
        lines = request.env['sale.order.line'].sudo().search([
            ('order_id.partner_id', '=', partner.id),
            ('order_id.state', 'in', ('sale', 'done')),
            ('product_id', 'in', variant_ids),
        ])
        return any(float_is_zero(l.price_total or 0.0, precision_rounding=rounding)
                   for l in lines)

    @staticmethod
    def _disciplines_in(products):
        """Disciplines actually present in the data, in a stable display order."""
        present = {(p.fitness_class_type or 'any') for p in products}
        return [d for d in ('barre', 'reformer', 'any') if d in present]

    @staticmethod
    def _discipline_label(key):
        _ = request.env._
        return {
            'barre':    _('Barre'),
            'reformer': _('Reformer'),
            'any':      _('All disciplines'),
        }.get(key, key)

    @staticmethod
    def _payment_method_label(method):
        _ = request.env._
        return {
            # 'stripe' was missing, so a card order's own summary told the
            # student it was "paid by Not selected" on the signature step.
            'stripe':   _('Card (online)'),
            'bizum':    _('Bizum'),
            'transfer': _('Bank Transfer'),
        }.get(method, _('Not selected'))

    @staticmethod
    def _payment_details():
        ICP = request.env['ir.config_parameter'].sudo()
        return {
            key.rsplit('.', 1)[1]: (ICP.get_param(key) or default)
            for key, default in PAYMENT_PARAM_DEFAULTS.items()
        }

    @staticmethod
    def _format_price(amount, currency):
        symbol = currency.symbol if currency else '€'
        return f'{amount:.2f} {symbol}'

    def _order_lines_for(self, partner, product, plan):
        """The lines this purchase should carry, priced.

        One place builds them, and the summary is priced from the same
        helpers, so what the student was shown and what the order charges
        cannot drift apart.
        """
        # Built on the product, so the desk wizard sells exactly what checkout
        # sells - it now calls the same method rather than a narrower one. The
        # student price is still decided here, because the trial rule is a
        # portal rule and depends on who is asking; the months multiplier and
        # the matricula are the product's own and live with it.
        return product.fitness_order_line_vals(
            partner, plan=plan,
            period_price=self._student_price(partner, product))

    def _create_order(self, partner, product, method, plan=None):
        """Return the draft sale order for this purchase, reusing an abandoned
        one where possible.

        A student who taps Next, goes back and taps Next again used to leave a
        new draft behind on every attempt, cluttering Active Orders. We reuse
        an existing *draft* for the same partner and product instead.

        Only 'draft' qualifies. An order that is already sale/sent/done/cancel
        has been signed or acted on and must never be rewritten by a fresh
        checkout attempt.
        """
        variant = product.product_variant_ids[:1]
        if not variant:
            return None

        if product.fitness_is_subscription_plan and plan is None:
            plan = self._selected_plan(product, None)

        line_vals = self._order_lines_for(partner, product, plan)
        if not line_vals:
            return None

        existing = request.env['sale.order'].sudo().search([
            ('partner_id', '=', partner.id),
            ('state', '=', 'draft'),
        ], order='id desc')
        for candidate in existing:
            lines = candidate.order_line
            # Ours to reuse only if it is for the same membership or pack. The
            # line count is not the test any more: a first membership carries a
            # registration line too, and switching plan can add or remove it,
            # so the draft is rebuilt from line_vals rather than patched.
            if not lines or lines[0].product_id.id != variant.id:
                continue
            if any(l.product_id.product_tmpl_id.id not in (
                    product.id, (self._matricula_product() or product).id)
                    for l in lines):
                continue        # something else was added to it; leave it be
            # The plan is written first, on its own, and the lines follow in a
            # second write. Sending both together silently threw the price
            # away: plan_id is a dependency of the line's price_unit compute,
            # so changing it in the same write re-triggers that compute after
            # our own figure has landed and puts the product's one-month price
            # back. The order kept its three-month plan and dropped to a third
            # of the money - a quarterly membership at 585.00 became 195.00,
            # billed every three months, for as long as it ran.
            #
            # Only a reused draft could reach it, which is why nothing caught
            # it: a new order writes the plan and the lines at create, where
            # an explicit price_unit is honoured. Reuse is the ordinary case -
            # it is what "Next, back, Next" does - and a real member's order
            # sat on production priced that way. See the double-submit test in
            # tests/test_subscription_payment.py.
            if (plan and 'plan_id' in request.env['sale.order']._fields
                    and candidate.plan_id != plan):
                candidate.write({'plan_id': plan.id})
                candidate.flush_recordset()
            candidate.write({
                'fitness_payment_method': method,
                'fitness_terms_accepted_on': fields.Datetime.now(),
                # Rebuilt, not re-priced. A draft can be days old: a promotion
                # can have started or expired, and the student can have come
                # back on a different plan, which changes both the amount and
                # whether the registration fee belongs on it at all.
                'order_line': [(5, 0, 0)] + [(0, 0, v) for v in line_vals],
            })
            _logger.info(
                '[CHECKOUT] Reusing draft order %s for partner %s / product %s '
                '(plan=%s, %d line(s))',
                candidate.name, partner.id, variant.id,
                plan.name if plan else '-', len(line_vals))
            return candidate

        vals = {
            'partner_id': partner.id,
            'order_line': [(0, 0, v) for v in line_vals],
            'fitness_payment_method': method,
            'fitness_terms_accepted_on': fields.Datetime.now(),
        }

        # Subscription plans need a recurrence plan for Odoo to treat the order
        # as a subscription. Guarded so a database without the subscription app
        # simply creates a normal order.
        #
        # The plan is the student's choice, validated against what was actually
        # offered, falling back to the product's own. This used to be
        # search([], limit=1), which is not a choice but an accident of
        # ordering: it always returned Monthly, so Yearly could not be bought
        # from the portal at all and every membership was signed up monthly
        # whatever it had been sold as.
        if product.fitness_is_subscription_plan and 'plan_id' in request.env['sale.order']._fields:
            if not plan:
                # Named explicitly rather than taken off the top of the table,
                # so an unset product keeps today's behaviour instead of
                # changing the moment somebody adds a plan.
                plan = request.env.ref('sale_subscription.subscription_plan_month',
                                       raise_if_not_found=False)
                plan = plan.sudo() if plan else plan
                _logger.info(
                    "[CHECKOUT] %s has no billing plan set; falling back to "
                    "Monthly for order creation.", product.display_name)
            if plan:
                vals['plan_id'] = plan.id

        return request.env['sale.order'].sudo().create(vals)

    def _own_draft_order(self, order_id):
        """The order must belong to the logged-in student and still be unsigned."""
        order = request.env['sale.order'].sudo().browse(order_id)
        if not order.exists():
            return None
        if order.partner_id != request.env.user.partner_id:
            return None
        if order.state not in ('draft', 'sent'):
            return None
        return order

    def _credit_pools(self, partner_id):
        """All active credit pools for the stat card, newest-expiring last.

        The arithmetic lives on res.partner so the admin backend shows the
        student exactly the number the student sees. Do not reimplement it
        here: two copies drift the first time a credit rule changes.
        """
        partner = request.env['res.partner'].sudo().browse(partner_id)
        return partner._fitness_credit_pools() if partner.exists() else []

    def _trial_pool_appended(self, partner, pools):
        """Add the unclaimed trial to the home card's pools, named as itself.

        The counter reads res.partner._fitness_credit_pools(), which builds
        pools from subscriptions and package lines. An unclaimed trial is
        neither - it owns no order and no credit until the booking that claims
        it mints one - so the card showed nothing at all to a student who
        does in fact still have their free class to come, and Home said nothing
        about the one thing it should have been offering them.

        It is added here rather than on res.partner deliberately. Whether a
        trial is still on offer depends on _trial_offer_open() and
        _trial_entitlement_used(), which live in this controller with the rest
        of the trial workflow; moving them down to the model to satisfy a
        display would disturb the one part of this system least worth
        disturbing. res.partner keeps answering the question it was asked -
        what credit does this student own - and the answer stays correct: none.

        Labelled as a trial, never as a credit. The admin backend reads the
        same pools, and telling a manager a student holds "1 credit" when they
        own nothing would misstate what the studio is owed.

        Appended rather than prepended so primary_credit stays whatever the
        student actually paid for: someone holding a real pack should still see
        that pack's number first.
        """
        if not partner or not self._trial_offer_open():
            return pools
        if self._trial_entitlement_used(partner):
            return pools
        # Nor once she has asked. "1 free trial available" beside a request
        # already sitting with the studio reads as a second one going spare,
        # and the badge links straight back to the form.
        if self._pending_trial_request(partner):
            return pools
        _ = request.env._
        return list(pools) + [{
            'remaining': 1,
            'total': 0,
            'display': '1',
            'label': _('free trial available'),
            'credits_available_text': _('1 free trial available'),
            'is_trial': True,
            # Where tapping it goes. The balance page counts what the studio
            # owes, which for an unclaimed trial is nothing, so the badge used
            # to lead somewhere that flatly contradicted it. A trial is asked
            # for; this is where you ask.
            'href': '/my/trial',
        }]

    def _primary_credit(self, partner_id):
        """Return the most relevant credit pool, or None. Used by pages that
        show a single stat (not the paged home card).

        The unclaimed trial is considered here rather than at each call site.
        Adding it to the home page alone made home say "1 free trial available"
        while the Balance page it links to said 0, which is a contradiction a
        student meets by tapping the number they were just shown. Seven pages
        ask this question; asking it in one place is the only way they agree.

        Appended, not prepended, so this only ever fills a gap: a student with
        real credit still sees the number they paid for, and the trial surfaces
        only when there is nothing else to show. The credit *total* is
        untouched - a trial is an entitlement, not a balance, and the ledger
        arithmetic is anchored on what the studio actually owes.
        """
        partner = request.env['res.partner'].sudo().browse(partner_id)
        pools = self._trial_pool_appended(
            partner if partner.exists() else None,
            self._credit_pools(partner_id),
        )
        return pools[0] if pools else None

    def _owned_class_types(self, partner_id):
        """Disciplines this student has actually paid for and can still use.

        Split out from _eligible_class_types so the trial can be asked about
        on its own. A student who owns a source for a discipline is an
        ordinary student in that discipline, whatever else they are entitled
        to - which is the difference between offering someone their free trial
        and spending it on a class they had already paid for.
        """
        eligible = set()
        subs = request.env['sale.order'].sudo().search([
            ('partner_id', '=', partner_id),
            ('subscription_state', '=', '3_progress'),
            ('fitness_subscription_product_id', '!=', False),
        ])
        for sub in subs:
            product = sub.fitness_subscription_product_id
            self._collect_type(eligible, product.fitness_class_type)
            # A combined membership entitles them to both disciplines, and the
            # second one is only named on the product.
            self._collect_type(eligible, product.fitness_secondary_class_type)

        # The shared spendable rule, so a discipline is offered only when
        # something that can pay for it exists: a cancelled order's line
        # used to put "Reservar" on classes the engine then refused.
        SOL = request.env['sale.order.line'].sudo()
        lines = SOL.search(SOL._fitness_spendable_domain(
            partner=request.env['res.partner'].sudo().browse(partner_id)))
        for line in lines:
            # The line's own pool discipline: a combo's two lines report one
            # each, so a member whose Barre pool is spent but whose Reformer
            # pool is not is offered Reformer only.
            self._collect_type(
                eligible, line.fitness_class_type or line.product_id.fitness_class_type)

        # An unclaimed trial is a source too. It owns nothing yet - no order,
        # no credit - so everything above answers with an empty set and the
        # schedule renders with no classes in it at all. A student is meant to
        # browse both disciplines before choosing, which they cannot do if the
        # page they are sent to is empty. This ends by itself: the booking that
        # claims the trial makes _trial_entitlement_used true, and the next
        # page load falls back to whatever they actually own - nothing, and the
        # ordinary "go and buy something" prompt.
        return eligible

    def _eligible_class_types(self, partner_id):
        """Disciplines this student can book right now.

        What they own, and nothing else. An unclaimed trial used to be added
        here, which opened both timetables and put a Book button on every
        class - and booking one claimed the entitlement outright. A trial is
        asked for and placed by the studio now, so it is not something to book
        with; _trial_request_open answers for it instead, and the page offers
        the request form rather than a button that would spend it.

        An approved trial is not affected: approval mints a real order, the
        trial products are packages, and the credit shows up here like any
        other.
        """
        return self._owned_class_types(partner_id)

    def _trial_request_open(self, partner):
        """This student's free trial is still theirs to ask for.

        Asked by the schedule, which needs to tell two empty-handed students
        apart: one who has nothing because they have not bought anything, and
        one who has nothing yet because their free class has not been
        requested. The first is sent to the shop, the second to the form.

        False for anybody holding a credit - they are an ordinary student in
        that discipline, whatever else they are entitled to, and must not be
        interrupted with an offer while they are trying to book.
        """
        if not partner or not self._trial_offer_open():
            return False
        if self._trial_entitlement_used(partner):
            return False
        return not self._owned_class_types(partner.id)

    def _trial_awaiting_studio(self, partner):
        """She has asked for her free trial and the studio has not answered.

        A state the app had no word for. _trial_request_open answers whether
        the trial is still hers to ask for, which stays true while a request
        sits in the studio's list - so every screen that asked it went on
        telling her to request the class she had already requested, and the
        form behind the button refuses a second one. Home was given the
        distinction when that was noticed on Home; the shop banner, the three
        empty-state prompts and the timetable hint were never asked.

        Narrow on purpose: it is False once the trial has been taken, so a
        student whose class has been placed is an ordinary student again.
        """
        if not partner or self._trial_entitlement_used(partner):
            return False
        return bool(self._pending_trial_request(partner))

    def _no_sources_prompt(self, partner):
        """What to say to a student who cannot book anything yet.

        One place, because the schedule says it in three - the available list,
        an empty My Schedule, and the foot of a full one - and the class detail
        page says it in a fourth. They used to be able to drift apart.
        """
        _ = request.env._
        if self._trial_awaiting_studio(partner):
            # Asked and waiting: there is nothing for her to do here, and the
            # form the other branch points at would refuse her.
            return {
                # Home's exact term, not a longer version of it. Both this
                # and the CTA below are already in the Spanish and Catalan
                # catalogues; a reworded sentence would be a new msgid and
                # would reach a Spanish student in English.
                'no_sources_msg': _('Your trial request is with the studio'),
                'no_sources_cta': _('Weekly Timetable'),
                'no_sources_href': '/my/timetable',
            }
        if self._trial_request_open(partner):
            return {
                'no_sources_msg': _('Your first class is free. The studio '
                                    'arranges trial classes, so tell us what '
                                    'you would like and when.'),
                # The same words as Home and the shop, deliberately: one
                # request, one name for it, wherever a student meets it.
                'no_sources_cta': _('Request your free trial class'),
                'no_sources_href': '/my/trial',
            }
        return {
            'no_sources_msg': _('Time to move! Pick a membership, package, or '
                                'class and reserve your spot.'),
            'no_sources_cta': _('See options'),
            'no_sources_href': '/my/packages',
        }

    def _trial_booking_exempt(self, partner, event):
        """Is this booking being paid for by a trial credit?

        The seven-day window exists to stop students hoarding slots months
        ahead on credits they renew monthly. A trial is neither: the studio
        chooses the class and may well choose one further out than a week, and
        the page must not then refuse to show the button for the class it just
        confirmed.

        Only a held credit counts. It used to also answer yes for a trial that
        had not been claimed at all, back when pressing Book was what claimed
        it; nothing claims a trial from this page any more.
        """
        if not partner:
            return False
        credit = self._unused_trial_credit(partner)
        if not credit:
            return False
        disc = (event.class_type_id.classroom_type
                or (event.classroom_id.classroom_type if event.classroom_id else ''))
        return (credit.fitness_class_type
                or credit.product_id.fitness_class_type or '') == disc

    @staticmethod
    def _collect_type(eligible_set, class_type):
        if class_type == 'any':
            eligible_set.update(['barre', 'reformer'])
        elif class_type:
            eligible_set.add(class_type)

    @staticmethod
    def _has_seats(event):
        if not event.capacity:
            return True
        return event.booked_seats < event.capacity

    @staticmethod
    def _discipline_matches(event, eligible_types):
        if not event.class_type_id:
            return False
        return event.class_type_id.classroom_type in eligible_types


    # ══════════════════════════════════════════════════════════
    #  FULL WEEKLY TIMETABLE
    # ══════════════════════════════════════════════════════════

    # The studio's own timezone. Used only as a fallback for the timetable:
    # _user_tz() answers UTC when a student has no tz set, and on a page whose
    # entire purpose is "what time is this class" that would silently show
    # every slot two hours out. A physical studio's timetable is far better
    # defaulted to the studio's clock than to UTC.

    def _timetable_tz(self):
        """Same clock as everything else now - see _user_tz."""
        try:
            return pytz.timezone(STUDIO_TZ)
        except pytz.UnknownTimeZoneError:
            return pytz.UTC

    @http.route('/my/timetable', type='http', auth='user', website=True, sitemap=False)
    def timetable(self, discipline=None, **kw):
        """The studio's full weekly timetable, independent of what a student owns.

        A reference view, deliberately distinct from /my/studio: that page
        answers "what can I book right now" and hides everything a student has
        no credit for. This one answers "what does the studio run, and when",
        which a student needs before deciding what to buy.

        Rows come from fitness.class.schedule - the recurring definitions the
        studio actually edits - so there is no second copy of the timetable to
        drift. Each row is then matched to its next real occurrence through
        recurrence_id, which is what makes a slot tappable and gives the times
        a concrete instant to be converted from (a weekday plus a float hour
        cannot be converted across a DST boundary on its own).

        BOTH disciplines are rendered and the toggle switches them client-side.
        The first version navigated between two URLs, which reloaded the page
        and made the view jump as the browser restored scroll against a
        different layout height. Nothing here is secret, the payload is small,
        and swapping a class on two containers cannot jump.
        """
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        _ = request.env._
        partner = request.env.user.partner_id
        now = fields.Datetime.now()
        tz = self._timetable_tz()

        active = discipline if discipline in ('reformer', 'barre') else 'reformer'
        eligible_types = self._eligible_class_types(partner.id)
        # An approved trial mints a real order and shows up in eligible_types
        # like any other credit, so holding nothing here means she holds
        # nothing - but it does not mean she has nothing coming. A student
        # waiting on her trial was told to tap a class and see the options,
        # and the only option she can act on is a form that would refuse her.
        awaiting_trial = self._trial_awaiting_studio(partner)

        # No private schedules: the studio's timetable is the same for
        # everyone, and a private class is in its student's My Schedule.
        schedules = request.env['fitness.class.schedule'].sudo().search([
            ('active', '=', True),
            ('class_type_id.session_type', '!=', 'private'),
        ])

        # One batched read of upcoming occurrences for every schedule on the
        # page, then matched back in Python. Asking per row turned this into
        # one search per slot.
        recurrences = schedules.mapped('recurrence_id')
        upcoming = request.env['calendar.event'].sudo().search([
            ('recurrence_id', 'in', recurrences.ids),
            ('is_fitness_class', '=', True),
            ('class_state', '!=', 'cancelled'),
            ('start', '>', now),
        ], order='start asc')
        next_by_recurrence = {}
        for ev in upcoming:
            next_by_recurrence.setdefault(ev.recurrence_id.id, ev)

        booked_event_ids = set(
            request.env['fitness.booking'].search([
                ('student_id', '=', partner.id),
                ('state', 'in', ('booked', 'no_show')),
                ('class_start', '>', now),
            ]).mapped('calendar_event_id.id')
        )

        day_names = self._weekday_labels()
        buckets = {'reformer': {}, 'barre': {}}

        for sched in schedules:
            disc = sched.class_type_id.classroom_type
            if disc not in buckets:
                continue
            ev = next_by_recurrence.get(sched.recurrence_id.id)
            if not ev:
                # Schedule ended, or the horizon cron has not run. There is no
                # class to show and nothing to link to, and a row that cannot
                # be tapped is exactly what this page is meant not to have.
                continue
            local = pytz.UTC.localize(ev.start).astimezone(tz)
            time_label = local.strftime('%H:%M')
            weekday = local.weekday()

            already = ev.id in booked_event_ids
            seats_left = max(0, ev.capacity - ev.booked_seats) if ev.capacity else None

            # Every row is an ordinary link to the class's own page, which is
            # where the three booking states are explained. The grid used to
            # decide them itself and render unbookable classes as dead rows,
            # so a student could see a class and have no way to find out why
            # they could not have it.
            state = 'book'
            if already:
                state = 'booked'
            elif seats_left == 0:
                state = 'full'

            buckets[disc].setdefault(weekday, []).append({
                'time': time_label,
                'name': sched.class_type_id.name,
                # Reformer reads blue and Barre brown, so the two rooms are
                # tellable apart in the list and not only by which tab is
                # selected. One flat colour per discipline, matching the
                # toggle: the per-class-type shading in class_colors is held
                # back for the calendar view. One class sets the background
                # and its measured text colour together.
                'shade': class_colors.solid_class(disc),
                'desc': sched.class_type_id.description or '',
                'teacher': sched.teacher_user_id.name or '',
                'room': sched.classroom_id.name or '',
                'state': state,
                'href': '/my/classes/%d' % ev.id,
                'event_id': ev.id,
            })

        disciplines = {}
        for disc, by_weekday in buckets.items():
            days = []
            for idx in range(7):
                slots = sorted(by_weekday.get(idx, []), key=lambda s: s['time'])
                if slots:
                    days.append({'label': day_names[idx], 'slots': slots})
            disciplines[disc] = days

        # The list on this page is the weekly pattern - one row per schedule,
        # showing its next occurrence. The calendar wants the opposite: every
        # occurrence on the date it actually falls on. 'upcoming' is already
        # that set, batched above, so no second query.
        cal_days, cal_meta = request.env['fitness.calendar.grid'].build(
            upcoming, tz, now.astimezone(tz).date() if now.tzinfo
            else pytz.UTC.localize(now).astimezone(tz).date(),
            booked_event_ids=booked_event_ids,
            dow_labels=[d[:3] for d in self._weekday_labels()])

        return request.render('fitness_portal.portal_timetable', {
            'page_name': 'timetable',
            'calendar_days': cal_days,
            'calendar_meta': cal_meta,
            **self._calendar_labels(request.env._),
            'disciplines': disciplines,
            'active_discipline': active,
            'has_credit': bool(eligible_types),
            'tz_label': str(tz),
            'title': _('Timetable'),
            'subtitle': _('Every class we run, week by week'),
            'lbl_reformer': _('Reformer'),
            'lbl_barre': _('Barre'),
            'lbl_empty': _('No classes scheduled for this discipline yet.'),
            'lbl_booked': _('Booked'),
            'lbl_full': _('Full'),
            'lbl_open': _('Open'),
            'lbl_buy_hint': (
                _('Your trial request is with the studio')
                if awaiting_trial else
                _('You have no credit for these classes yet — tap any class to see the options.')),
        })

    def _short_date(self, dt):
        """"Mon 8 Sep" in the active language, for the booking-window notice."""
        lang = request.env.lang or studio_lang(request.env)
        if _BABEL_OK:
            try:
                return _babel_format_date(dt.date(), format='EEE d MMM', locale=lang)
            except Exception:
                pass
        return dt.strftime('%d/%m')

    def _weekday_labels(self):
        """Monday-first weekday names in the active language."""
        lang = request.env.lang or studio_lang(request.env)
        if _BABEL_OK:
            try:
                # 2024-01-01 was a Monday, so +idx walks Mon..Sun.
                base = _date_cls(2024, 1, 1)
                return [
                    _babel_format_date(base + timedelta(days=i), format='EEEE',
                                       locale=lang).capitalize()
                    for i in range(7)
                ]
            except Exception:
                pass
        _ = request.env._
        return [_('Monday'), _('Tuesday'), _('Wednesday'), _('Thursday'),
                _('Friday'), _('Saturday'), _('Sunday')]

    # ══════════════════════════════════════════════════════════
    #  Message the Studio
    # ══════════════════════════════════════════════════════════

    @http.route('/my/messages', type='http', auth='user', website=True, sitemap=False)
    def messages_page(self, sent=None, error=None, prefill=None, **kw):
        user = request.env.user
        is_student = user.has_group(STUDENT_GROUP)
        is_teacher = user.has_group('fitness_core.group_fitness_teacher')
        if not (is_student or is_teacher):
            return request.redirect('/my')

        conversation = request.env['fitness.studio.conversation'].sudo().search([
            ('user_id', '=', user.id),
        ], order='write_date desc', limit=1)

        messages = conversation.message_ids.sorted('create_date') if conversation else []

        return request.render('fitness_portal.portal_messages', {
            'conversation': conversation,
            'messages':     messages,
            'sent':         bool(sent),
            'error':        error,
            'is_teacher':   is_teacher,
            'prefill':      (prefill or '').strip()[:300],
        })

    @http.route('/my/messages/send', type='http', auth='user',
                methods=['POST'], website=True, sitemap=False)
    def messages_send(self, body=None, **kw):
        user = request.env.user
        is_student = user.has_group(STUDENT_GROUP)
        is_teacher = user.has_group('fitness_core.group_fitness_teacher')
        if not (is_student or is_teacher):
            return request.redirect('/my')

        body = (body or '').strip()
        if not body:
            return request.redirect('/my/messages?error=empty')
        if len(body) > 2000:
            return request.redirect('/my/messages?error=toolong')

        role = 'Instructor' if is_teacher else 'Student'

        Conv = request.env['fitness.studio.conversation'].sudo()
        conversation = Conv.search([('user_id', '=', user.id)], order='write_date desc', limit=1)
        if not conversation:
            conversation = Conv.create({
                'user_id':    user.id,
                'partner_id': user.partner_id.id,
                'role':       role,
            })

        request.env['fitness.studio.message'].sudo().create({
            'conversation_id': conversation.id,
            'author_id':       user.id,
            'is_admin':        False,
            'body':            body,
        })
        return request.redirect('/my/messages?sent=1')

    @http.route('/my/message-studio', type='http', auth='user', website=True, sitemap=False)
    def message_studio_page(self, **kw):
        return request.redirect('/my/messages')

    # ══════════════════════════════════════════════════════════
    #  Language
    # ══════════════════════════════════════════════════════════

    @http.route('/my/language', type='http', auth='user', website=True, sitemap=False)
    def language_picker(self, **kw):
        mv_lang = (request.httprequest.cookies.get('mv_lang') or request.env.lang
                   or studio_lang(request.env))
        partner = request.env.user.partner_id
        full_name = partner.name or ''
        return request.render('fitness_portal.portal_language_picker', {
            'current_lang':  mv_lang,
            'student_name':  full_name.split()[0] if full_name else '',
        })

    @http.route('/my/set_lang', type='http', auth='user', website=False, sitemap=False, csrf=False)
    def set_lang(self, lang=None, redirect='/my', **kw):
        valid_langs = {'en_US', 'es_ES', 'ca_ES'}
        if lang in valid_langs:
            request.env.user.sudo().write({'lang': lang})
            request.session.context = dict(request.session.context or {}, lang=lang)
        response = request.redirect(redirect or '/my')
        if lang in valid_langs:
            response.set_cookie('mv_lang', lang, max_age=365 * 24 * 3600, path='/', samesite='Lax', httponly=False)
            response.set_cookie('frontend_lang', lang, max_age=365 * 24 * 3600, path='/', samesite='Lax', httponly=False)
        return response


# ── Module-level helper: locale-aware day group label ──────────────────────

def _time_ago(diff, _=lambda s: s):
    """Human 'time since' used by both the bell API and the archive page."""
    total_secs = int(diff.total_seconds())
    if diff.days >= 1:
        return _('%dd ago') % diff.days
    if total_secs >= 3600:
        return _('%dh ago') % (total_secs // 3600)
    if total_secs >= 60:
        return _('%dm ago') % (total_secs // 60)
    return _('Just now')


def _day_label(d, today, tomorrow, _=lambda s: s, lang='en_US'):
    """Return a translated, formatted day label for a given date."""
    if d == today:
        return _('Today')
    if d == tomorrow:
        return _('Tomorrow')
    if _BABEL_OK:
        try:
            label = _babel_format_date(d, format='EEEE d MMM', locale=lang)
            return label.rstrip('.').upper()
        except Exception:
            pass
    return d.strftime('%A') + ' ' + str(d.day) + ' ' + d.strftime('%b')


# ──────────────────────────────────────────────────────────────────────────────
#  Stripe / online payment page for fitness package checkout
# ──────────────────────────────────────────────────────────────────────────────

class FitnessPackagePayment(_OdooPaymentPortal):
    """Renders the Stripe (online) payment page for fitness package orders.

    Inherits PaymentPortal only to get _create_transaction() / _validate_transaction_kwargs().
    The actual transaction JSON route is the sale module's existing
    /my/orders/<id>/transaction — we just render the payment form pointing there.
    """

    @http.route('/my/packages/pay/<int:order_id>', type='http', auth='user',
                website=True, sitemap=False)
    def packages_stripe_pay(self, order_id, **kw):
        """Display the online payment form for a draft fitness package order."""
        if not request.env.user.has_group(STUDENT_GROUP):
            return request.redirect('/my')

        order_sudo = request.env['sale.order'].sudo().browse(order_id)
        if not order_sudo.exists():
            return request.redirect('/my/packages')
        if order_sudo.partner_id != request.env.user.partner_id:
            return request.redirect('/my/packages')
        if order_sudo.state not in ('draft', 'sent'):
            # Already confirmed (payment succeeded previously).
            return request.redirect('/my/packages?bought=1')

        partner = request.env.user.partner_id
        company = request.env.company
        currency = order_sudo.currency_id or company.currency_id
        amount = order_sudo.amount_total

        availability_report = {}
        # sale_order_id is not optional decoration: it is the only way Odoo
        # learns this payment is for a subscription.
        # sale_subscription._is_tokenization_required() keys off it, and
        # without it a quarterly membership is priced and rendered as an
        # ordinary one-off. The transaction is then created with
        # tokenize=False, Stripe's intent carries no setup_future_usage, and
        # the card element - which does know a recurring plan must save the
        # card - confirms with off_session. Stripe refuses the mismatch:
        #   "The provided setup_future_usage (off_session) does not match the
        #    expected setup_future_usage (null)."
        # A real member hit that three times on a Mastercard before it was
        # found. Packs were never affected, because nothing needs saving.
        providers_sudo = request.env['payment.provider'].sudo()._get_compatible_providers(
            company.id,
            partner.id,
            amount,
            currency_id=currency.id,
            sale_order_id=order_sudo.id,
            report=availability_report,
        )
        payment_methods_sudo = request.env['payment.method'].sudo()._get_compatible_payment_methods(
            providers_sudo.ids,
            partner.id,
            currency_id=currency.id,
            sale_order_id=order_sudo.id,
            report=availability_report,
        )
        tokens_sudo = request.env['payment.token'].sudo()._get_available_tokens(
            providers_sudo.ids, partner.id,
        )

        # Ensure the order has an access token — the sale portal's transaction
        # route (/my/orders/<id>/transaction) uses it for public-user auth.
        # For logged-in portal users it acts as a fallback; the ACL check passes
        # first, but sending it avoids a 403 if session ever expires mid-flow.
        access_token = order_sudo._portal_ensure_token()

        # payment.method_form template requires this mapping of provider_id → bool
        # (whether to offer the "Save card" checkbox for each provider).
        # Same reason as above: the mapping decides whether the card is saved,
        # and on a subscription that is not the member's choice to make - the
        # studio cannot charge next quarter without it.
        if _PAYMENT_OK and hasattr(self, '_compute_show_tokenize_input_mapping'):
            show_tokenize_input_mapping = self._compute_show_tokenize_input_mapping(
                providers_sudo, sale_order_id=order_sudo.id
            )
        else:
            show_tokenize_input_mapping = {
                p.id: bool(p.allow_tokenization) and not request.env.user._is_public()
                for p in providers_sudo
            }

        line = order_sudo.order_line[:1]
        product = line.product_id.product_tmpl_id if line else None
        full_name = partner.name or ''

        return request.render('fitness_portal.portal_packages_pay', {
            'order':                order_sudo,
            'product':              product,
            'amount':               amount,
            'currency':             currency,
            'partner_id':           partner.id,
            'providers_sudo':       providers_sudo,
            'payment_methods_sudo': payment_methods_sudo,
            'tokens_sudo':          tokens_sudo,
            'availability_report':  availability_report,
            'show_tokenize_input_mapping': show_tokenize_input_mapping,
            # Point at the sale portal's existing transaction-creation route so
            # payment.transaction.sale_order_ids is set automatically and
            # _post_process() can call order.action_confirm() on payment success.
            'transaction_route':    f'/my/orders/{order_id}/transaction',
            # Carries a marker so the landing page knows she has just
            # come back from paying. Without it a card or Bizum return
            # is indistinguishable from opening the shop, and she was
            # shown no confirmation at all.
            'landing_route':        '/my/packages?from_payment=1',
            'access_token':         access_token,
            'student_name':         full_name.split()[0] if full_name else '',
            'back_url':             (f'/my/packages/{product.id}/checkout'
                                     if product else '/my/packages'),
            # Set when a signature-step confirmation was refused for want of a
            # payment, so the student is told why they landed back here.
            'error_msg':            kw.get('error') or None,
        })
