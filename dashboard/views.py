import json
import re
import csv
import calendar
import functools
from likhalaya_project.image_validation import sanitize_image
from io import BytesIO
from decimal import Decimal, InvalidOperation
from datetime import timedelta, date

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

import zipfile

from django.shortcuts import render, redirect, get_object_or_404
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.db import transaction
from .chat_helpers import chat_inbox
from django.db.models import Sum, Count, Q, Avg, Case, When, Value, IntegerField, F, ExpressionWrapper, DecimalField
from django.db.models.functions import TruncMonth, TruncDate, Coalesce, ExtractYear
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.http import HttpResponse, JsonResponse
from django.core.paginator import Paginator
from django.urls import reverse
from django.views.decorators.http import require_POST


def _safe_next(request, next_url, fallback):
    """Only follow a `next` value if it's a same-site, safe redirect target.
    Prevents an attacker from crafting a POST with next=https://evil.example
    to redirect a staff member off-site after an action."""
    if next_url and url_has_allowed_host_and_scheme(
        url=next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url
    return fallback

from store.models import Product, Category, ContactMessage, LivelihoodVideo, ProductImage, ProductSize, ProductDesign, MessageReply, Partner, clean_subject
from store.forms import ProductForm, ProductImageFormSet, PartnerForm
from likhalaya_project.rate_limit import throttle

# Exports do real work (unfiltered table pull + in-memory workbook build
# with per-row styling), so cap how often one staff account can trigger
# them — a runaway script/refresh loop shouldn't be able to repeatedly
# force that cost.
EXPORT_MAX_PER_HOUR = 20


def _export_throttle_key(request):
    return f'dashboard_export:{request.user.pk}'
from orders.models import Order, OrderItem, Notification, OrderStatusError, GCashQRCode, GCashQRRemovalRequest, ShippingRate
from accounts.models import CustomUser, ActivityLog
from accounts.activity import log_activity
from dashboard.models import MonthlyPeriod, Expense


def _parse_variant_post(post):
    """Parse the Size → Design fields (size-<i>-*, design-<i>-<j>-*)
    submitted by the product form. Returns (sizes, errors); does NOT touch
    the database. A size is just Small/Medium/Large — it has no price of
    its own (that always comes from the Product's Pricing & Inventory
    fields). A design is a photo + title only. `sizes` is a list of dicts:
      {'index', 'id', 'name', 'is_active', 'delete', 'designs': [
          {'index', 'id', 'title', 'is_active', 'delete'}
      ]}
    """
    errors = []
    valid_names = {'S', 'M', 'L'}
    size_indices = sorted(set(
        int(m.group(1)) for k in post
        for m in [re.match(r'^size-(\d+)-name$', k)] if m
    ))

    sizes = []
    for si in size_indices:
        p = f'size-{si}-'
        delete = bool(post.get(p + 'DELETE'))
        name = (post.get(p + 'name') or '').strip().upper()
        size_entry = {
            'index': si, 'id': post.get(p + 'id') or None,
            'name': name, 'is_active': bool(post.get(p + 'is_active')),
            'delete': delete, 'designs': [],
        }
        if not delete and name not in valid_names:
            errors.append(f'Size #{si + 1}: choose Small, Medium, or Large.')

        design_indices = sorted(set(
            int(m.group(1)) for k in post
            for m in [re.match(rf'^design-{si}-(\d+)-title$', k)] if m
        ))
        for di in design_indices:
            dp = f'design-{si}-{di}-'
            d_delete = bool(post.get(dp + 'DELETE'))
            title = (post.get(dp + 'title') or '').strip()
            color = (post.get(dp + 'color') or '').strip()
            if not d_delete and not delete and not title:
                errors.append(f'Size "{name}": every design needs a title.')
            raw_stock = (post.get(dp + 'stock') or '').strip()
            try:
                stock = max(0, int(raw_stock)) if raw_stock else 0
            except (TypeError, ValueError):
                stock = 0
                if not d_delete and not delete:
                    errors.append(f'Size "{name}" · "{title or "design"}": quantity must be a whole number.')
            size_entry['designs'].append({
                'index': di, 'id': post.get(dp + 'id') or None,
                'title': title, 'color': color,
                'is_active': bool(post.get(dp + 'is_active')),
                'delete': d_delete, 'stock': stock,
            })
        sizes.append(size_entry)

    return sizes, errors


def _parse_direct_designs(post):
    """Designs for a product WITHOUT sizes: fields sdesign-<j>-title/color/stock/is_active/id/DELETE."""
    errors, designs = [], []
    idx = sorted(set(int(m.group(1)) for k in post
                     for m in [re.match(r'^sdesign-(\d+)-title$', k)] if m))
    for di in idx:
        p = f'sdesign-{di}-'
        d_delete = bool(post.get(p + 'DELETE'))
        title = (post.get(p + 'title') or '').strip()
        raw = (post.get(p + 'stock') or '').strip()
        try:
            stock = max(0, int(raw)) if raw else 0
        except (TypeError, ValueError):
            stock = 0
            if not d_delete:
                errors.append(f'"{title or "design"}": quantity must be a whole number.')
        if not d_delete and not title:
            errors.append('Every design needs a title.')
        designs.append({'index': di, 'id': post.get(p + 'id') or None, 'title': title,
                        'color': (post.get(p + 'color') or '').strip(),
                        'is_active': bool(post.get(p + 'is_active')),
                        'delete': d_delete, 'stock': stock})
    return designs, errors


def _clean_variant_images(files):
    """The size/design photo inputs (design-*-image, sdesign-*-image) aren't
    Django form fields, so check them here. Returns a list of error strings."""
    errors = []
    for key in list(files.keys()):
        if key.endswith('-image') and key.startswith(('design-', 'sdesign-')):
            error = sanitize_image(files[key])
            if error:
                errors.append(f'Design photo: {error}')
    return errors


def _apply_direct_designs(product, designs, files):
    """Create/update/delete the product's own designs (no-size mode), then
    recalculate total stock as the sum of the active designs."""
    for d in designs:
        if d['delete']:
            if d['id']:
                ProductDesign.objects.filter(pk=d['id'], parent_product=product).delete()
            continue
        image_file = files.get(f"sdesign-{d['index']}-image")
        if d['id']:
            obj = get_object_or_404(ProductDesign, pk=d['id'], parent_product=product)
            obj.title, obj.color = d['title'], d['color']
            obj.is_active, obj.order, obj.stock = d['is_active'], d['index'], d['stock']
            if image_file:
                obj.image = image_file
            obj.save()
        else:
            ProductDesign.objects.create(
                parent_product=product, title=d['title'], color=d['color'], image=image_file,
                is_active=d['is_active'], order=d['index'], stock=d['stock'],
            )
    product.recalculate_stock()


def _size_panels(product):
    """Always return exactly 3 panels — Small, Medium, Large — in that
    fixed order, each paired with its existing ProductSize (or None if the
    merchant hasn't added anything under that tier yet). This is what lets
    the "Sizes & Designs" section in the product form show fixed S/M/L
    slots instead of a size picker: the sizes already exist conceptually
    via the Pricing & Inventory fields, so here it's designs-only."""
    codes = [('S', 'Small'), ('M', 'Medium'), ('L', 'Large')]
    existing = {}
    if product and product.pk:
        for s in product.sizes.all():
            existing.setdefault(s.name, s)
    return [{'code': code, 'label': label, 'size': existing.get(code)} for code, label in codes]


def _simple_stock(post):
    """Plain stock number typed for a product that does NOT use sizes."""
    try:
        return max(0, int((post.get('simple_stock') or '').strip() or 0))
    except (TypeError, ValueError):
        return 0


def _uses_sizes_initial(product):
    """Does this existing product currently use the size picker?"""
    return bool(product.has_variants or product.has_size_pricing)


def _apply_variants(product, sizes, files):
    """Create/update/delete ProductSize + ProductDesign rows for `product`
    from the parsed `sizes` structure (see _parse_variant_post). Must run
    inside a transaction, and only after `_parse_variant_post` reported no
    errors."""
    for s in sizes:
        if s['delete']:
            if s['id']:
                ProductSize.objects.filter(pk=s['id'], product=product).delete()
            continue

        has_any_design = any(not d['delete'] for d in s['designs'])
        if not s['id'] and not s['is_active'] and not has_any_design:
            # A fixed Small/Medium/Large panel the merchant never touched
            # (left inactive, no designs added) — don't create a blank
            # ProductSize row for it.
            continue

        if s['id']:
            size_obj = get_object_or_404(ProductSize, pk=s['id'], product=product)
            size_obj.name = s['name']
            size_obj.is_active = s['is_active']
            size_obj.order = s['index']
            size_obj.save()
        else:
            size_obj = ProductSize.objects.create(
                product=product, name=s['name'],
                is_active=s['is_active'], order=s['index'],
            )

        for d in s['designs']:
            if d['delete']:
                if d['id']:
                    ProductDesign.objects.filter(pk=d['id'], product_size=size_obj).delete()
                continue

            image_file = files.get(f"design-{s['index']}-{d['index']}-image")
            # Each design carries its OWN quantity, entered directly in the
            # form — it is never derived from another field. The product's
            # overall stock is instead derived FROM these (see the
            # `product.recalculate_stock()` call after this loop).
            if d['id']:
                design_obj = get_object_or_404(ProductDesign, pk=d['id'], product_size=size_obj)
                design_obj.title = d['title']
                design_obj.color = d['color']
                design_obj.is_active = d['is_active']
                design_obj.order = d['index']
                design_obj.stock = d['stock']
                if image_file:
                    design_obj.image = image_file
                design_obj.save()
            else:
                ProductDesign.objects.create(
                    product_size=size_obj, title=d['title'], color=d['color'],
                    image=image_file, is_active=d['is_active'], order=d['index'], stock=d['stock'],
                )

    # The admin never edits total stock directly — it's always the sum of
    # every active design's own quantity, recalculated here after every
    # create/update/delete pass over the size/design tree.
    product.recalculate_stock()


# ─── Decorators ────────────────────────────────────────────────────────────────
def staff_required(view_func):
    @functools.wraps(view_func)
    @login_required
    def wrapper(request, *args, **kwargs):
        if not request.user.is_staff_user():
            messages.error(request, 'Access denied. Staff only.')
            return redirect('store:home')
        return view_func(request, *args, **kwargs)
    return wrapper


def admin_required(view_func):
    @functools.wraps(view_func)
    @login_required
    def wrapper(request, *args, **kwargs):
        if not request.user.is_admin_user():
            messages.error(request, 'Access denied. Admins only.')
            return redirect('dashboard:home')
        return view_func(request, *args, **kwargs)
    return wrapper


def courier_required(view_func):
    """Allows our own delivery couriers, plus admins (who can act on behalf
    of any courier). Regular staff accounts are NOT couriers."""
    @functools.wraps(view_func)
    @login_required
    def wrapper(request, *args, **kwargs):
        if not (request.user.is_courier_user() or request.user.is_admin_user()):
            messages.error(request, 'Access denied. Delivery couriers only.')
            return redirect('store:home')
        return view_func(request, *args, **kwargs)
    return wrapper


def _xlsx_bytes(wb):
    """
    Save an openpyxl Workbook to bytes with [Content_Types].xml and _rels/.rels
    placed first in the zip archive. openpyxl doesn't guarantee this ordering,
    and while Microsoft Excel is lenient about it, WPS Office's parser is not —
    files that open fine in Excel can fail to open ("Unable to open file") in
    WPS unless the standard OPC entry order is respected. Re-packaging the zip
    this way makes the export open cleanly in both.
    """
    raw = BytesIO()
    wb.save(raw)
    raw.seek(0)

    src = zipfile.ZipFile(raw)
    names = src.namelist()
    priority = ['[Content_Types].xml', '_rels/.rels', 'xl/workbook.xml', 'xl/_rels/workbook.xml.rels']
    ordered = [n for n in priority if n in names] + [n for n in names if n not in priority]

    out = BytesIO()
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
        for n in ordered:
            z.writestr(n, src.read(n))
    out.seek(0)
    return out.getvalue()


# ─── Dashboard Home ─────────────────────────────────────────────────────────────
@staff_required
def dashboard_home(request):
    # Local time (Asia/Manila), not UTC — otherwise "today" and "this month"
    # roll over at 8:00 AM Philippine time instead of midnight.
    now = timezone.localtime()
    thirty_days_ago = now - timedelta(days=30)
    seven_days_ago = now - timedelta(days=7)

    # ── True calendar-month boundaries (not a rolling 30-day window) ──
    # "This month" = 1st of current month through now.
    # "Last month" = 1st through last day of the previous month.
    # Nothing is ever deleted — these are just date filters on the same Order table,
    # so the numbers naturally roll over to ₱0 on the 1st of a new month.
    this_month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_month_end = this_month_start - timedelta(microseconds=1)
    last_month_start = last_month_end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    # Same revenue-recognition rule as the Reports page: a delivered order
    # counts in the month it was delivered (falls back to the order date for
    # legacy orders), so Dashboard and Reports always agree.
    delivered_orders = Order.objects.filter(status='delivered').annotate(
        revenue_date=Coalesce('delivery_confirmed_at', 'created_at')
    )
    this_month_revenue = delivered_orders.filter(
        revenue_date__gte=this_month_start
    ).aggregate(t=Sum('total'))['t'] or 0
    last_month_revenue = delivered_orders.filter(
        revenue_date__gte=last_month_start, revenue_date__lt=this_month_start
    ).aggregate(t=Sum('total'))['t'] or 0

    # % change vs last month, for a "up/down from last month" indicator on the card
    if last_month_revenue:
        revenue_change_pct = round(((this_month_revenue - last_month_revenue) / last_month_revenue) * 100, 1)
    else:
        revenue_change_pct = None  # no previous month to compare against

    stats = {
        'total_orders': Order.objects.count(),
        'orders_today': Order.objects.filter(created_at__date=now.date()).count(),
        'total_revenue': delivered_orders.aggregate(t=Sum('total'))['t'] or 0,
        'monthly_revenue': this_month_revenue,
        'last_month_revenue': last_month_revenue,
        'revenue_change_pct': revenue_change_pct,
        'pending_orders': Order.objects.filter(status='pending').count(),
        'confirmed_orders': Order.objects.filter(status='confirmed').count(),
        'delivered_orders': Order.objects.filter(status='delivered').count(),
        'cancelled_orders': Order.objects.filter(status='cancelled').count(),
        'total_products': Product.objects.filter(is_active=True).count(),
        'low_stock': Product.objects.filter(stock__lte=5, is_active=True).count(),
        'out_of_stock': Product.objects.filter(stock=0, is_active=True).count(),
        'total_customers': CustomUser.objects.filter(role='customer').count(),
        'total_staff': CustomUser.objects.filter(role='staff').count(),
        'new_customers': CustomUser.objects.filter(role='customer', created_at__gte=thirty_days_ago).count(),
        'total_messages': ContactMessage.objects.count(),
        'unread_messages': ContactMessage.objects.filter(is_read=False).count(),
        'total_categories': Category.objects.filter(is_active=True).count(),
    }

    # Chart 1: weekly orders, last 8 weeks (trend - is business picking up?)
    # Weeks run Sunday 12:00 AM to Saturday 11:59 PM (new week starts at the midnight
    # between Saturday and Sunday); the last bar is the current (in-progress) week.
    today = now.date()
    this_week_start = today - timedelta(days=(today.weekday() + 1) % 7)
    weekly_orders = []
    weekly_labels = []
    for i in range(7, -1, -1):
        week_start = this_week_start - timedelta(weeks=i)
        week_end = week_start + timedelta(days=6)
        cnt = Order.objects.filter(
            created_at__date__gte=week_start,
            created_at__date__lte=week_end,
        ).count()
        weekly_orders.append(cnt)
        if week_start.month == week_end.month:
            weekly_labels.append(f"{week_start.strftime('%b %d')} - {week_end.strftime('%d')}")
        else:
            weekly_labels.append(f"{week_start.strftime('%b %d')} - {week_end.strftime('%b %d')}")

    # Chart 2: order status distribution (only statuses that actually have orders,
    # so the legend/chart isn't cluttered with zero-count slices)
    status_display = dict(Order.STATUS_CHOICES)
    status_colors = {
        'pending': '#f39c12', 'confirmed': '#3498db', 'processing': '#1abc9c',
        'shipped': '#9b59b6', 'delivered': '#27ae60', 'cancelled': '#e74c3c',
    }
    status_counts = {s[0]: Order.objects.filter(status=s[0]).count() for s in Order.STATUS_CHOICES}
    status_counts = {k: v for k, v in status_counts.items() if v > 0}

    recent_orders = (Order.objects.exclude(sales_channel=Order.CHANNEL_WALK_IN)
                     .select_related('user').prefetch_related('items').order_by('-created_at')[:10])
    low_stock_products = Product.objects.filter(stock__lte=5, is_active=True).select_related('category').order_by('stock', 'name')[:5]
    recent_customers = CustomUser.objects.filter(role='customer').order_by('-created_at')[:5]

    ctx = {
        'stats': stats,
        'recent_orders': recent_orders,
        'low_stock_products': low_stock_products,
        'recent_customers': recent_customers,
        'chart_weekly_labels': json.dumps(weekly_labels),
        'chart_weekly_orders': json.dumps(weekly_orders),
        'chart_status_labels': json.dumps([status_display[k] for k in status_counts.keys()]),
        'chart_status_data': json.dumps(list(status_counts.values())),
        'chart_status_colors': json.dumps([status_colors[k] for k in status_counts.keys()]),
    }
    return render(request, 'dashboard/home.html', ctx)


# ─── Messages ───────────────────────────────────────────────────────────────────
@staff_required
def message_list(request):
    messages_qs = ContactMessage.objects.order_by('-created_at')
    read_filter = request.GET.get('read', '')
    search = request.GET.get('q', '')
    type_filter = request.GET.get('type', '')
    if read_filter in {'true', 'false'}:
        messages_qs = messages_qs.filter(is_read=(read_filter == 'true'))
    if type_filter in dict(ContactMessage.INQUIRY_CHOICES):
        messages_qs = messages_qs.filter(inquiry_type=type_filter)
    else:
        type_filter = ''
    if search:
        messages_qs = messages_qs.filter(Q(name__icontains=search) | Q(subject__icontains=search) | Q(email__icontains=search))
    # Combine messages from the same sender (matched by email) into one row.
    # The row shows the newest message; counts cover the whole group.
    groups = {}
    for m in messages_qs:
        key = (m.email or '').strip().lower() or f'id-{m.pk}'
        g = groups.get(key)
        if g is None:
            g = groups[key] = {'msg': m, 'count': 0, 'unread': 0}
        g['count'] += 1
        if not m.is_read:
            g['unread'] += 1
    paginator = Paginator(list(groups.values()), 10)
    page_obj = paginator.get_page(request.GET.get('page'))
    return render(request, 'dashboard/messages/list.html', {
        'messages_list': page_obj,
        'page_obj': page_obj,
        'read_filter': read_filter,
        'type_filter': type_filter,
        'search': search,
        'chat_rows': chat_inbox(search, read_filter) if page_obj.number == 1 else [],
    })


@staff_required
def message_mark_all_read(request):
    if request.method == 'POST':
        updated = ContactMessage.objects.filter(is_read=False).update(is_read=True)
        if updated:
            messages.success(request, f'Marked {updated} message(s) as read.')
        else:
            messages.info(request, 'No unread messages.')
    return redirect(_safe_next(request, request.POST.get('next'), 'dashboard:message_list'))


# Fields that are NOT shown as "detail rows" in an inquiry bubble (they are
# either shown elsewhere, or are internal bookkeeping fields).
_INQUIRY_DETAIL_SKIP = {
    'id', 'customer', 'name', 'email', 'subject', 'message', 'inquiry_type',
    'status', 'staff_notes', 'is_read', 'created_at', 'updated_at',
    'is_deleted', 'deleted_at', 'deleted_by',
}


def _inquiry_details(thread):
    """Extra form fields of an inquiry (phone, location, item, quantity...)
    as [(label, value)] rows, plus an optional reference image URL."""
    from django.db import models as dj_models
    details = []
    image_url = ''
    for f in thread._meta.concrete_fields:
        if f.name in _INQUIRY_DETAIL_SKIP or f.is_relation:
            continue
        if isinstance(f, (dj_models.DateTimeField, dj_models.DateField, dj_models.BooleanField)):
            continue
        val = getattr(thread, f.name, None)
        if isinstance(f, (dj_models.ImageField, dj_models.FileField)):
            if val:
                try:
                    image_url = val.url
                except ValueError:
                    pass
            continue
        if f.choices:
            val = getattr(thread, f'get_{f.name}_display')()
        if val in (None, ''):
            continue
        label = str(f.verbose_name)
        details.append((label[:1].upper() + label[1:], str(val)))
    return details, image_url


def _parse_quote(raw):
    """Turn a stored MessageReply.quoted_text into {subject, body, time}.
    Older replies stored plain text only, so fall back to that."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return {
                'subject': clean_subject(data.get('s', '')),
                'body': data.get('b', ''),
                'time': data.get('t', ''),
            }
    except (ValueError, TypeError):
        pass
    return {'subject': '', 'body': raw, 'time': ''}


@staff_required
def message_detail(request, pk):
    msg = get_object_or_404(ContactMessage, pk=pk)
    if request.method == 'POST':
        if request.POST.get('form') == 'reply':
            body = request.POST.get('reply_body', '').strip()
            image = request.FILES.get('image')
            if image:
                image_error = sanitize_image(image)
                if image_error:
                    messages.error(request, image_error)
                    return redirect('dashboard:message_detail', pk=pk)
            # Staff can pick which of this customer's inquiries the reply goes on
            # (the "Reply" button on a message). Only the same customer's own
            # inquiries are allowed; anything else falls back to the opened one.
            target = msg
            reply_to = request.POST.get('reply_to', '').strip()
            if reply_to.isdigit() and msg.customer_id:
                target = ContactMessage.objects.filter(pk=int(reply_to), customer_id=msg.customer_id).first() or msg
            # Snapshot of the message being replied to (shown as a quote above
            # the reply): the inquiry subject, the message text (if any) and
            # its time. Only kept when staff actually used the Reply button.
            quoted_text = ''
            if reply_to:
                quoted_text = json.dumps({
                    's': target.subject,
                    'b': request.POST.get('reply_quote', '').strip()[:300],
                    't': request.POST.get('reply_quote_time', '').strip()[:40],
                })
            if body or image:
                MessageReply.objects.create(
                    thread=target,
                    staff=request.user,
                    is_staff_reply=True,
                    quoted_text=quoted_text,
                    body=body,
                    image=image,
                    is_read_by_staff=True,
                    is_read_by_customer=False,
                )
                if target.customer_id:
                    Notification.objects.create(
                        user=target.customer,
                        contact_message=target,
                        message=f'You have a new reply to your inquiry: "{target.subject}"',
                    )
                messages.success(request, 'Reply sent.')
            return redirect('dashboard:message_detail', pk=pk)

        new_status = request.POST.get('status')
        if new_status in dict(ContactMessage.STATUS_CHOICES):
            msg.status = new_status
        msg.staff_notes = request.POST.get('staff_notes', msg.staff_notes)
        msg.save(update_fields=['status', 'staff_notes'])
        messages.success(request, 'Request updated.')
        return redirect('dashboard:message_detail', pk=pk)

    # Opening a conversation marks the WHOLE conversation read: every inquiry
    # from this sender (same account or same email), not just the newest one
    # the list row links to. The list groups by email, so marking only this
    # one message left the rest unread.
    sender_q = Q(pk=msg.pk)
    if msg.customer_id:
        sender_q |= Q(customer_id=msg.customer_id)
    sender_email = (msg.email or '').strip()
    if sender_email:
        sender_q |= Q(email__iexact=sender_email)
    sender_ids = list(ContactMessage.objects.filter(sender_q).values_list('pk', flat=True))
    ContactMessage.objects.filter(pk__in=sender_ids, is_read=False).update(is_read=True)
    MessageReply.objects.filter(
        thread_id__in=sender_ids, is_staff_reply=False, is_read_by_staff=False
    ).update(is_read_by_staff=True)
    msg.is_read = True

    # Build one merged, chronological conversation covering every inquiry this
    # customer account has ever sent (not just this one), so staff can see
    # the whole history in a single thread. Guest/unlinked requests (no
    # customer account) fall back to showing just this one inquiry.
    if msg.customer_id:
        account_threads = list(
            ContactMessage.objects.filter(customer_id=msg.customer_id)
            .order_by('created_at')
            .prefetch_related('replies__staff')
        )
    else:
        account_threads = [msg]

    timeline = []
    for thread in account_threads:
        details, image_url = _inquiry_details(thread)
        text = (thread.message or '').strip()
        # Hide the plain message text when the same text is already shown
        # as one of the detail rows (e.g. "Partnership details").
        show_body = bool(text) and text not in {v.strip() for _, v in details}
        timeline.append({
            'is_staff_reply': False,
            'sender_name': thread.name,
            'body': thread.message,
            'created_at': thread.created_at,
            'subject': thread.display_subject,
            'thread_pk': thread.pk,
            'is_current': thread.pk == msg.pk,
            'starts_thread': True,
            'type_display': thread.get_inquiry_type_display(),
            'details': details,
            'image_url': image_url,
            'reply_image_url': '',
            'quote': None,
            'show_body': show_body,
        })
        for reply in thread.replies.all():
            if reply.is_staff_reply:
                sender_name = (reply.staff.get_full_name() if reply.staff else '') or (reply.staff.username if reply.staff else 'Staff')
            else:
                sender_name = thread.name
            reply_image_url = ''
            if reply.image:
                try:
                    reply_image_url = reply.image.url
                except ValueError:
                    reply_image_url = ''
            timeline.append({
                'is_staff_reply': reply.is_staff_reply,
                'sender_name': sender_name,
                'body': reply.body,
                'created_at': reply.created_at,
                'subject': thread.display_subject,
                'thread_pk': thread.pk,
                'is_current': thread.pk == msg.pk,
                'is_read_by_customer': reply.is_read_by_customer,
                'starts_thread': False,
                'type_display': '',
                'details': [],
                'image_url': '',
                'reply_image_url': reply_image_url,
                'quote': _parse_quote(reply.quoted_text),
                'show_body': True,
            })
    timeline.sort(key=lambda e: e['created_at'])
    # Group back-to-back messages from the same sender when they were sent
    # within 5 minutes of the previous one: the name is shown once and only the
    # last message of the group shows the time. A new header starts when the
    # sender changes or the gap is longer than 5 minutes.
    prev = None
    for e in timeline:
        e['is_continuation'] = bool(
            prev
            and prev['is_staff_reply'] == e['is_staff_reply']
            and prev['sender_name'] == e['sender_name']
            and (e['created_at'] - prev['created_at']).total_seconds() <= 300
        )
        # Avatar: show it only when the sender changes (any time gap), so the
        # same person's profile picture isn't repeated down the conversation.
        e['hide_avatar'] = bool(
            prev
            and prev['is_staff_reply'] == e['is_staff_reply']
            and prev['sender_name'] == e['sender_name']
        )
        e['subject_changed'] = bool(e['is_continuation'] and prev.get('subject') != e.get('subject'))
        prev = e
    for i, e in enumerate(timeline):
        nxt = timeline[i + 1] if i + 1 < len(timeline) else None
        e['show_time'] = not (nxt and nxt['is_continuation'])

    last_staff_reply = msg.replies.filter(is_staff_reply=True).order_by('-created_at').first()
    handled_by = last_staff_reply.staff if last_staff_reply and last_staff_reply.staff else None
    last_activity_at = timeline[-1]['created_at'] if timeline else msg.created_at

    # Sidebar inbox list — same search/filter behaviour as the plain list view,
    # so switching between conversations doesn't lose context.
    inbox_qs = ContactMessage.objects.order_by('-created_at').prefetch_related('replies')
    read_filter = request.GET.get('read', '')
    search = request.GET.get('q', '')
    if read_filter in {'true', 'false'}:
        inbox_qs = inbox_qs.filter(is_read=(read_filter == 'true'))
    if search:
        inbox_qs = inbox_qs.filter(Q(name__icontains=search) | Q(subject__icontains=search) | Q(email__icontains=search))
    inbox_messages = inbox_qs[:50]

    return render(request, 'dashboard/messages/detail.html', {
        'message': msg,
        'replies': msg.replies.all(),
        'timeline': timeline,
        'account_thread_count': len(account_threads),
        'inbox_messages': inbox_messages,
        'handled_by': handled_by,
        'last_activity_at': last_activity_at,
        'read_filter': read_filter,
        'search': search,
        'chat_rows': chat_inbox(search, read_filter),
    })


@staff_required
def message_delete(request, pk):
    msg = get_object_or_404(ContactMessage, pk=pk)
    if request.method == 'POST':
        # From the Messages list, scope=all archives the whole conversation
        # shown in that row: every message from the same sender email (the
        # list groups rows by email). Otherwise only this one message.
        if request.POST.get('scope') == 'all':
            email = (msg.email or '').strip()
            group_qs = ContactMessage.objects.filter(Q(pk=msg.pk) | Q(email__iexact=email)) if email else ContactMessage.objects.filter(pk=msg.pk)
            archived = 0
            for m in list(group_qs):
                m.archive(by_user=request.user)
                archived += 1
            if archived > 1:
                messages.success(request, f'{archived} messages moved to the Archive.')
            else:
                messages.success(request, 'Message moved to the Archive.')
        else:
            msg.archive(by_user=request.user)
            messages.success(request, 'Message moved to the Archive.')
        return redirect('dashboard:message_list')
    return redirect('dashboard:message_detail', pk=pk)


def _archive_redirect(tab):
    """Send the admin back to the Archive page on the same tab they acted from."""
    return redirect(f"{reverse('dashboard:archive')}?tab={tab}")


@admin_required
def message_restore(request, pk):
    msg = get_object_or_404(ContactMessage.all_objects, pk=pk, is_deleted=True)
    if request.method == 'POST':
        msg.restore()
        log_activity(request, 'restore', f'Restored message "{msg.subject}"',
                     resource='ContactMessage', resource_label=msg.subject)
        messages.success(request, f'Message "{msg.subject}" restored.')
    return _archive_redirect('messages')


@admin_required
def message_delete_permanent(request, pk):
    msg = get_object_or_404(ContactMessage.all_objects, pk=pk, is_deleted=True)
    if request.method == 'POST':
        subject = msg.subject
        log_activity(request, 'delete', f'Permanently deleted message "{subject}"',
                     resource='ContactMessage', resource_label=subject)
        msg.delete()
        messages.success(request, f'Message "{subject}" permanently deleted.')
    return _archive_redirect('messages')


# ─── Products ───────────────────────────────────────────────────────────────────
@staff_required
def product_list(request):
    products = Product.objects.select_related('category', 'partner').order_by('-created_at')
    q = request.GET.get('q', '')
    cat_filter = request.GET.get('category', '')
    status_filter = request.GET.get('status', '')
    owner_filter = request.GET.get('owner', '')
    if owner_filter == 'ours':
        products = products.filter(partner__isnull=True)
    elif owner_filter.isdigit():
        products = products.filter(partner_id=int(owner_filter))
    else:
        owner_filter = ''
    if q:
        products = products.filter(Q(name__icontains=q) | Q(artisan_name__icontains=q))
    if cat_filter:
        products = products.filter(category__id=cat_filter)
    if status_filter == 'active':
        products = products.filter(is_active=True)
    elif status_filter == 'inactive':
        products = products.filter(is_active=False)
    elif status_filter == 'low_stock':
        products = products.filter(stock__lte=5)
    paginator = Paginator(products, 15)
    page_obj = paginator.get_page(request.GET.get('page'))
    return render(request, 'dashboard/products/list.html', {
        'products': page_obj,
        'page_obj': page_obj,
        'q': q,
        'categories': Category.objects.filter(is_active=True),
        'cat_filter': cat_filter,
        'status_filter': status_filter,
        'owner_filter': owner_filter,
        'partners': Partner.objects.order_by('name'),
    })


@staff_required
def product_detail(request, pk):
    product = get_object_or_404(
        Product.objects.select_related('category').prefetch_related(
            'extra_images', 'sizes__designs'
        ),
        pk=pk
    )
    gallery_by_size = {'General': [], 'Small': [], 'Medium': [], 'Large': []}
    size_labels = {'S': 'Small', 'M': 'Medium', 'L': 'Large'}
    for img in product.extra_images.all():
        label = size_labels.get(img.size, 'General')
        gallery_by_size[label].append(img)

    # Build the Size → Designs tree for the redesigned Variants section,
    # plus dynamic summary counts (sizes/designs/total stock). Nothing here
    # is hard-coded — it's all derived from this product's own rows.
    # Sizes are shown only while "This product has sizes" is ON (at least
    # one active size). When it is OFF, old size rows are just switched off
    # and must not appear here; the product's own designs are shown instead.
    uses_sizes = product.has_variants
    size_rows = list(product.sizes.all().order_by('order', 'id')) if uses_sizes else []
    total_designs = 0
    total_stock = 0
    for s in size_rows:
        designs = list(s.designs.all().order_by('order', 'id'))
        s.design_list = designs
        s.design_count = len(designs)
        s.stock_total = sum(d.stock for d in designs if d.is_active)
        # A switched-off size does not count in the totals
        if s.is_active:
            total_designs += sum(1 for d in designs if d.is_active)
            total_stock += s.stock_total
    # Sizes with no designs are still listed, but not counted in the Sizes total
    sizes_with_designs = sum(1 for s in size_rows if s.is_active and s.design_count > 0)
    direct_designs = [] if uses_sizes else list(product.direct_designs.all().order_by('order', 'id'))
    direct_stock = sum(d.stock for d in direct_designs if d.is_active)

    return render(request, 'dashboard/products/detail.html', {
        'product': product,
        'gallery_by_size': gallery_by_size,
        'size_rows': size_rows,
        'direct_designs': direct_designs,
        'direct_stock': direct_stock,
        'variant_summary': {
            'size_count': sizes_with_designs,
            'design_count': total_designs,
            'total_stock': total_stock,
        },
    })


@staff_required
def product_create(request):
    uses_sizes, simple_stock = True, 0
    if request.method == 'POST':
        uses_sizes = request.POST.get('uses_sizes') == '1'
        simple_stock = _simple_stock(request.POST)
        form = ProductForm(request.POST, request.FILES, user=request.user)
        image_formset = ProductImageFormSet(request.POST, request.FILES, prefix='images')
        direct_designs = []
        if uses_sizes:
            variant_sizes, variant_errors = _parse_variant_post(request.POST)
        else:
            variant_sizes = []
            direct_designs, variant_errors = _parse_direct_designs(request.POST)
        variant_errors = list(variant_errors) + _clean_variant_images(request.FILES)
        if form.is_valid() and image_formset.is_valid() and not variant_errors:
            with transaction.atomic():
                product = form.save(commit=False)
                if not uses_sizes:
                    # Simple product: one price, one stock number, no size picker.
                    product.price_medium = None
                    product.price_max = None
                    product.stock = simple_stock
                product.save()
                image_formset.instance = product
                image_formset.save()
                if uses_sizes:
                    _apply_variants(product, variant_sizes, request.FILES)
                else:
                    _apply_direct_designs(product, direct_designs, request.FILES)
            log_activity(request, 'create', f'Created product "{product.name}"',
                         resource='Product', resource_label=product.name,
                         new_value=f'{product.price_display} · stock {product.stock}')
            messages.success(request, f'Product "{product.name}" created successfully!')
            return redirect('dashboard:product_list')
        for err in variant_errors:
            messages.error(request, err)
    else:
        form = ProductForm(user=request.user)
        image_formset = ProductImageFormSet(prefix='images')
    return render(request, 'dashboard/products/form.html', {
        'form': form, 'image_formset': image_formset, 'title': 'Add Product',
        'size_panels': _size_panels(None), 'direct_designs': [],
        'uses_sizes': uses_sizes, 'simple_stock': simple_stock,
    })


@staff_required
def product_edit(request, pk):
    product = get_object_or_404(Product, pk=pk)
    uses_sizes, simple_stock = _uses_sizes_initial(product), product.stock
    if request.method == 'POST':
        uses_sizes = request.POST.get('uses_sizes') == '1'
        simple_stock = _simple_stock(request.POST)
        # Snapshot every trackable field before the form overwrites them,
        # so the activity log reports whichever ones actually changed
        # (not just price/stock — description, active status,
        # category, artisan, and image all count too).
        old_values = {
            'name': product.name,
            'materials_used': product.materials_used,
            'description': product.description,
            'category': product.category.name if product.category else '(none)',
            'price_min': product.price_min,
            'price_medium': product.price_medium,
            'price_max': product.price_max,
            'stock': product.stock,
            'is_active': product.is_active,
            'artisan_name': product.artisan_name,
            'owner': product.owner_label,
            'image': product.image.name if product.image else '',
        }
        form = ProductForm(request.POST, request.FILES, instance=product, user=request.user)
        image_formset = ProductImageFormSet(request.POST, request.FILES, instance=product, prefix='images')
        direct_designs = []
        if uses_sizes:
            variant_sizes, variant_errors = _parse_variant_post(request.POST)
        else:
            variant_sizes = []
            direct_designs, variant_errors = _parse_direct_designs(request.POST)
        variant_errors = list(variant_errors) + _clean_variant_images(request.FILES)
        if form.is_valid() and image_formset.is_valid() and not variant_errors:
            with transaction.atomic():
                obj = form.save(commit=False)
                if not uses_sizes:
                    # Simple product: one price, one stock number. Existing
                    # sizes/designs are kept but switched off (not deleted).
                    obj.price_medium = None
                    obj.price_max = None
                    obj.stock = simple_stock
                obj.save()
                image_formset.save()
                if uses_sizes:
                    _apply_variants(product, variant_sizes, request.FILES)
                    ProductDesign.objects.filter(parent_product=product).update(is_active=False)
                else:
                    ProductSize.objects.filter(product=product).update(is_active=False)
                    _apply_direct_designs(product, direct_designs, request.FILES)

            new_values = {
                'name': product.name,
                'materials_used': product.materials_used,
                'description': product.description,
                'category': product.category.name if product.category else '(none)',
                'price_min': product.price_min,
                'price_medium': product.price_medium,
                'price_max': product.price_max,
                'stock': product.stock,
                'is_active': product.is_active,
                    'artisan_name': product.artisan_name,
                'owner': product.owner_label,
                'image': product.image.name if product.image else '',
            }

            field_labels = {
                'name': 'Name',
                'materials_used': 'Materials used',
                'description': 'Description',
                'category': 'Category',
                'price_min': 'Min price',
                'price_medium': 'Medium price',
                'price_max': 'Max price',
                'stock': 'Stock',
                'is_active': 'Active status',
                'artisan_name': 'Artisan',
                'owner': 'Owner',
                'image': 'Image',
            }

            changes = []
            for field, old_val in old_values.items():
                new_val = new_values[field]
                if old_val != new_val:
                    if field == 'image':
                        old_display = old_val.rsplit('/', 1)[-1] if old_val else '(none)'
                        new_display = new_val.rsplit('/', 1)[-1] if new_val else '(none)'
                    elif field in ('description', 'materials_used'):
                        # Full text is kept here; the detail page truncates
                        # long values visually and offers a "see all" toggle.
                        old_display = old_val or '(empty)'
                        new_display = new_val or '(empty)'
                    elif field == 'is_active':
                        old_display = 'On' if old_val else 'Off'
                        new_display = 'On' if new_val else 'Off'
                    else:
                        old_display = old_val
                        new_display = new_val
                    changes.append(f'{field_labels[field]}: {old_display} → {new_display}')

            previous_value = '; '.join(changes) if changes else 'No fields changed'
            new_value = f'{len(changes)} field(s) updated' if changes else 'No fields changed'

            log_activity(request, 'update', f'Updated product "{product.name}"',
                         resource='Product', resource_label=product.name,
                         previous_value=previous_value,
                         new_value=new_value)
            messages.success(request, f'Product "{product.name}" updated!')
            return redirect('dashboard:product_list')
        for err in variant_errors:
            messages.error(request, err)
        if not form.is_valid():
            for field, field_errors in form.errors.items():
                label = form.fields[field].label if field in form.fields else field
                for fe in field_errors:
                    messages.error(request, f'{label}: {fe}')
        if not image_formset.is_valid():
            for fe in image_formset.non_form_errors():
                messages.error(request, fe)
            for i, img_form in enumerate(image_formset.forms):
                for field, field_errors in img_form.errors.items():
                    for fe in field_errors:
                        messages.error(request, f'Photo #{i + 1} — {field}: {fe}')
    else:
        form = ProductForm(instance=product, user=request.user)
        image_formset = ProductImageFormSet(instance=product, prefix='images')
    return render(request, 'dashboard/products/form.html', {
        'form': form, 'image_formset': image_formset,
        'title': 'Edit Product', 'product': product,
        'size_panels': _size_panels(product),
        'direct_designs': product.direct_designs.all().order_by('order', 'id'),
        'uses_sizes': uses_sizes, 'simple_stock': simple_stock,
    })


@admin_required
def product_delete(request, pk):
    product = get_object_or_404(Product, pk=pk)
    if request.method == 'POST':
        name = product.name
        old_snapshot = f'{product.price_display} · stock {product.stock}'
        product.archive(by_user=request.user)
        log_activity(request, 'delete', f'Archived product "{name}"',
                     resource='Product', resource_label=name,
                     previous_value=old_snapshot)
        messages.success(request, f'Product "{name}" moved to Archive. You can restore it anytime.')
        return redirect('dashboard:product_list')
    return render(request, 'dashboard/products/confirm_delete.html', {'product': product})


@admin_required
def product_restore(request, pk):
    product = get_object_or_404(Product.all_objects, pk=pk, is_deleted=True)
    if request.method == 'POST':
        product.restore()
        log_activity(request, 'restore', f'Restored product "{product.name}"',
                     resource='Product', resource_label=product.name)
        messages.success(request, f'Product "{product.name}" restored.')
    return _archive_redirect('products')


@admin_required
def product_delete_permanent(request, pk):
    product = get_object_or_404(Product.all_objects, pk=pk, is_deleted=True)
    if request.method == 'POST':
        name = product.name
        log_activity(request, 'delete', f'Permanently deleted product "{name}"',
                     resource='Product', resource_label=name)
        product.delete()
        messages.success(request, f'Product "{name}" permanently deleted.')
    return _archive_redirect('products')


# ─── Orders ─────────────────────────────────────────────────────────────────────
@staff_required
def order_list(request):
    # Walk-in (in-store) sales live on their own Walk-in Sales page.
    orders = (Order.objects.exclude(sales_channel=Order.CHANNEL_WALK_IN)
              .select_related('user').prefetch_related('items').order_by('-created_at'))
    status = request.GET.get('status', '')
    search = request.GET.get('q', '')
    payment = request.GET.get('payment', '')
    if status:
        orders = orders.filter(status=status)
    if search:
        orders = orders.filter(Q(full_name__icontains=search) | Q(email__icontains=search) | Q(pk__icontains=search))
    if payment:
        orders = orders.filter(payment_method=payment)
    paginator = Paginator(orders, 15)
    page_obj = paginator.get_page(request.GET.get('page'))
    return render(request, 'dashboard/orders/list.html', {
        'orders': page_obj,
        'page_obj': page_obj,
        'status_filter': status,
        'search': search,
        'payment_filter': payment,
        'status_choices': Order.STATUS_CHOICES,
        'payment_choices': Order.PAYMENT_CHOICES,
        'shipping_rates': ShippingRate.objects.all(),
    })


def _back_to_shipping():
    # The #shipping hash re-opens the Shipping Fees panel after a save.
    return redirect(reverse('dashboard:order_list') + '#shipping')


def _money(value, default=None, allow_blank=False):
    """Parse a peso amount from a form field. Returns Decimal, or `default`
    when blank and allowed; raises ValueError for bad / negative input."""
    raw = (value or '').strip().replace(',', '')
    if not raw:
        if allow_blank:
            return default
        raise ValueError('Amount required.')
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        raise ValueError('Enter a whole number.')
    if amount < 0 or amount > Decimal('99999'):
        raise ValueError('Amount must be between 0 and 99,999.')
    return amount.quantize(Decimal('1'), rounding='ROUND_HALF_UP')


@admin_required
@require_POST
def shipping_rate_save(request):
    """Create or update place-based shipping rates.

    Editing (rate_id given) changes one rate. Adding can take several
    barangays at once: one rate is saved per barangay with the same fee, and
    an existing rate for the same place is updated instead of duplicated."""
    province = 'Leyte'  # the shop delivers within Leyte only
    city = ' '.join(request.POST.get('city', '').split())
    barangays = []
    for b in request.POST.getlist('barangay'):
        b = ' '.join(b.split())
        if b and b.lower() not in [x.lower() for x in barangays]:
            barangays.append(b)
    try:
        if barangays and not city:
            raise ValueError('A barangay rate needs its city / municipality too.')
        base_fee = _money(request.POST.get('base_fee'))
    except ValueError as e:
        messages.error(request, f'Rate not saved: {e}')
        return _back_to_shipping()

    rate_id = request.POST.get('rate_id', '').strip()
    if rate_id:
        rate = get_object_or_404(ShippingRate, pk=rate_id)
        old = f'{rate.place_label}: ₱{rate.base_fee}'
        rate.province, rate.city, rate.barangay = province, city, (barangays[0] if barangays else '')
        rate.base_fee = base_fee
        rate.save()
        log_activity(request, 'update', f'Updated shipping rate {rate.place_label}: ₱{base_fee}',
                     resource='Shipping', resource_label=rate.place_label,
                     previous_value=old, new_value=f'₱{base_fee}')
        messages.success(request, f'Shipping rate for {rate.place_label} saved.')
        return _back_to_shipping()

    saved = []
    for brgy in (barangays or ['']):
        rate = ShippingRate.objects.filter(
            province__iexact=province, city__iexact=city, barangay__iexact=brgy,
        ).first() or ShippingRate(province=province, city=city, barangay=brgy)
        rate.base_fee = base_fee
        rate.is_active = True
        rate.save()
        saved.append(rate)
    if len(saved) == 1:
        label = saved[0].place_label
        msg = f'Shipping rate for {label} saved.'
    else:
        label = f'{len(saved)} barangays in {city}'
        msg = f'Saved ₱{base_fee} for {len(saved)} barangays in {city}.'
    log_activity(request, 'create', f'Added shipping rate {label}: ₱{base_fee}',
                 resource='Shipping', resource_label=label, new_value=f'₱{base_fee}')
    messages.success(request, msg)
    return _back_to_shipping()


@admin_required
@require_POST
def shipping_rate_toggle(request, pk):
    rate = get_object_or_404(ShippingRate, pk=pk)
    rate.is_active = not rate.is_active
    rate.save(update_fields=['is_active', 'updated_at'])
    log_activity(request, 'update', f'{"Enabled" if rate.is_active else "Disabled"} shipping rate {rate.place_label}',
                 resource='Shipping', resource_label=rate.place_label)
    messages.success(request, f'Rate for {rate.place_label} {"enabled" if rate.is_active else "disabled"}.')
    return _back_to_shipping()


@admin_required
@require_POST
def shipping_rate_delete(request, pk):
    rate = get_object_or_404(ShippingRate, pk=pk)
    label = rate.place_label
    rate.delete()
    log_activity(request, 'delete', f'Deleted shipping rate {label}',
                 resource='Shipping', resource_label=label)
    messages.success(request, f'Rate for {label} deleted.')
    return _back_to_shipping()


@staff_required
def order_detail(request, pk):
    order = get_object_or_404(Order, pk=pk)
    # Staff can also act as couriers (they can ship orders themselves), so
    # the assign dropdown includes both roles, not just role='courier'.
    couriers = CustomUser.objects.filter(role__in=['courier', 'staff'], is_active=True).order_by('first_name', 'username')
    return render(request, 'dashboard/orders/detail.html', {
        'order': order,
        'status_choices': Order.STATUS_CHOICES,
        'couriers': couriers,
    })


def _log_and_notify(request, order, old_status, new_status, note_message=None):
    if new_status != old_status:
        log_activity(
            request, 'status_change',
            f'Order {order.order_number} status: {old_status} → {new_status}',
            resource='Order', resource_label=order.order_number,
            previous_value=old_status, new_value=new_status,
        )
    if note_message and order.user:
        Notification.objects.create(user=order.user, order=order, message=note_message)


def _parse_eta(request):
    """Read the optional 'eta_days_min' / 'eta_days_max' POST fields.
    Blank -> None. Returns (min, max); raises OrderStatusError on junk."""
    def to_int(raw):
        raw = (raw or '').strip()
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError:
            raise OrderStatusError("Delivery days must be whole numbers.")
    return to_int(request.POST.get('eta_days_min')), to_int(request.POST.get('eta_days_max'))


@staff_required
@require_POST
def order_start_processing(request, pk):
    """Task action: 'Start Processing'. Pending -> Processing, no dropdown.
    The admin also enters the estimated delivery days here (e.g. 2 to 3)."""
    order = get_object_or_404(Order, pk=pk)
    old_status = order.status
    try:
        eta_min, eta_max = _parse_eta(request)
        if eta_min is None or eta_max is None:
            raise OrderStatusError("Please enter the estimated delivery days (e.g. 2 to 3) before starting.")
        if order.status != 'pending':
            raise OrderStatusError("Only a Pending order can be moved to Processing.")
        # Validate the estimate before changing anything, so a bad value
        # doesn't leave the order half-updated.
        if not (1 <= eta_min <= 60 and 1 <= eta_max <= 60):
            raise OrderStatusError("Delivery days must be between 1 and 60.")
        if eta_min > eta_max:
            raise OrderStatusError("The first number can't be bigger than the second. Example: 2 to 3 days.")
        order.start_processing()
        order.set_eta(eta_min, eta_max)
    except OrderStatusError as e:
        messages.error(request, str(e))
    else:
        _log_and_notify(
            request, order, old_status, order.status,
            note_message=f'Your order {order.order_number} is now being prepared. '
                         f'Estimated delivery: {order.eta_display}.',
        )
        messages.success(request, f'Order {order.order_number} is now being processed. Customer sees: {order.eta_display}.')
    return redirect('dashboard:order_detail', pk=pk)


@staff_required
@require_POST
def order_set_eta(request, pk):
    """Update (or clear) the estimated delivery days the customer sees."""
    order = get_object_or_404(Order, pk=pk)
    old_eta = order.eta_display
    try:
        eta_min, eta_max = _parse_eta(request)
        order.set_eta(eta_min, eta_max)
    except OrderStatusError as e:
        messages.error(request, str(e))
    else:
        new_eta = order.eta_display
        log_activity(
            request, 'update',
            f'Order {order.order_number} estimated delivery: {old_eta or "none"} → {new_eta or "none"}',
            resource='Order', resource_label=order.order_number,
            previous_value=old_eta, new_value=new_eta,
        )
        if new_eta and new_eta != old_eta and order.user:
            Notification.objects.create(
                user=order.user, order=order,
                message=f'Estimated delivery for your order {order.order_number}: {new_eta}.',
            )
        messages.success(request, f'Estimated delivery set to {new_eta}.' if new_eta else 'Estimated delivery cleared.')
    return redirect('dashboard:order_detail', pk=pk)


@staff_required
@require_POST
def order_mark_ready(request, pk):
    """Task action: 'Mark Ready for Delivery'. Processing -> Confirmed."""
    order = get_object_or_404(Order, pk=pk)
    old_status = order.status
    try:
        order.mark_ready_for_delivery()
    except OrderStatusError as e:
        messages.error(request, str(e))
    else:
        _log_and_notify(
            request, order, old_status, order.status,
            note_message=f'Your order {order.order_number} has been confirmed and is ready for delivery.',
        )
        messages.success(request, f'Order {order.order_number} is confirmed and ready for delivery.')
    return redirect('dashboard:order_detail', pk=pk)


@staff_required
@require_POST
def order_assign_courier(request, pk):
    """Assign one of our delivery personnel to handle pickup/delivery for
    this order. Does not change the order status by itself."""
    order = get_object_or_404(Order, pk=pk)
    courier_id = request.POST.get('courier_id')
    courier = CustomUser.objects.filter(pk=courier_id, role__in=['courier', 'staff']).first() if courier_id else None
    # Only an admin can assign someone else (or unassign). Staff can only take an order for themselves.
    if not request.user.is_admin_user() and (not courier or courier.pk != request.user.pk):
        messages.error(request, 'You can only assign an order to yourself.')
        return redirect('dashboard:order_detail', pk=pk)
    if courier_id and not courier:
        messages.error(request, 'Please select a valid courier.')
        return redirect('dashboard:order_detail', pk=pk)
    try:
        order.assign_courier(courier)
    except OrderStatusError as e:
        messages.error(request, str(e))
    else:
        log_activity(
            request, 'update',
            f'Order {order.order_number} assigned to courier: {courier.get_full_name() if courier else "unassigned"}',
            resource='Order', resource_label=order.order_number,
        )
        messages.success(request, f'Order {order.order_number} assigned to {courier.get_full_name() if courier else "no courier"}.')
    return redirect('dashboard:order_detail', pk=pk)


@staff_required
@require_POST
def order_cancel(request, pk):
    """Explicit, separate Cancel action — never part of the status dropdown."""
    order = get_object_or_404(Order, pk=pk)
    old_status = order.status
    try:
        order.cancel()
    except OrderStatusError as e:
        messages.error(request, str(e))
    else:
        _log_and_notify(request, order, old_status, order.status)
        messages.success(request, f'Order {order.order_number} has been cancelled.')
    return redirect('dashboard:order_detail', pk=pk)


@staff_required
@require_POST
def order_undo_cancel(request, pk):
    """Undo an accidental cancel: back to the previous status, stock re-deducted."""
    order = get_object_or_404(Order, pk=pk)
    old_status = order.status
    try:
        order.undo_cancel()
    except OrderStatusError as e:
        messages.error(request, str(e))
    else:
        _log_and_notify(request, order, old_status, order.status)
        messages.success(request, f'Order {order.order_number} has been restored to {order.get_status_display()}.')
    return redirect('dashboard:order_detail', pk=pk)


# ─── Walk-in (in-store) sales ───────────────────────────────────────────────────
# A walk-in sale is a normal Order with sales_channel='walk_in': cash only, no
# shipping, completed on the spot (status 'delivered'). Because it is a real
# delivered Order, Reports, the Excel export and the dashboard revenue pick it up
# automatically, and stock is deducted the same way the website checkout does it.
class WalkInError(Exception):
    """A walk-in sale couldn't be recorded (bad row, not enough stock...)."""


def _walkin_catalog():
    """Everything the walk-in form needs, as plain data for the page's JS."""
    products = (Product.objects.filter(is_active=True)
                .prefetch_related('sizes__designs', 'direct_designs')
                .order_by('name'))
    catalog = []
    for p in products:
        sizes = [s for s in p.sizes.all() if s.is_active]
        direct = [d for d in p.direct_designs.all() if d.is_active]
        item = {'id': p.pk, 'name': p.name, 'stock': p.stock,
                'price': str(p.price_min), 'sizes': [], 'designs': []}
        if sizes:
            item['kind'] = 'sizes_designs'
            for s in sizes:
                item['sizes'].append({
                    'code': s.name, 'name': s.get_name_display(),
                    'price': str(p.get_price_for_size(s.name)),
                    'designs': [{'id': d.pk, 'title': d.title or 'Design', 'stock': d.stock}
                                for d in s.designs.all() if d.is_active],
                })
        elif direct:
            item['kind'] = 'designs'
            item['designs'] = [{'id': d.pk, 'title': d.title or 'Design', 'stock': d.stock} for d in direct]
        elif p.has_size_pricing:
            item['kind'] = 'sizes_plain'
            for code, name, price in (('S', 'Small', p.price_small),
                                      ('M', 'Medium', p.price_medium),
                                      ('L', 'Large', p.price_large)):
                item['sizes'].append({'code': code, 'name': name, 'price': str(price),
                                      'stock': p.stock, 'designs': []})
        else:
            item['kind'] = 'plain'
        catalog.append(item)
    return catalog


def _walkin_parse_rows(post):
    """Read the sale rows from the POST (rows are keyed by row id, so a hidden
    size/design box can never shift the other values out of line)."""
    rows = []
    for rid in post.getlist('row_id'):
        row = {
            'product_id': (post.get(f'product_{rid}') or '').strip(),
            'size': (post.get(f'size_{rid}') or '').strip().upper(),
            'design_id': (post.get(f'design_{rid}') or '').strip(),
            'qty': (post.get(f'qty_{rid}') or '').strip(),
            'price': (post.get(f'price_{rid}') or '').strip(),
        }
        if row['product_id']:          # rows with no product chosen are simply skipped
            rows.append(row)
    return rows


def _walkin_record_sale(request, customer_name, contact, rows):
    """Create the order, its items and deduct stock - all or nothing."""
    if not rows:
        raise WalkInError('Add at least one product to the sale.')

    now = timezone.now()
    staff_name = request.user.get_full_name() or request.user.username
    with transaction.atomic():
        order = Order.objects.create(
            user=None,
            status='delivered',
            payment_method=Order.PAYMENT_CASH,
            sales_channel=Order.CHANNEL_WALK_IN,
            sold_by=request.user,
            full_name=customer_name or 'Walk-in Customer',
            email='',
            phone=contact,
            address='In-store purchase',
            city='', province='', zip_code='',
            notes=f'Walk-in sale recorded by {staff_name}.',
            subtotal=Decimal('0'), shipping_fee=Decimal('0'), total=Decimal('0'),
            delivery_confirmed_at=now,
        )
        subtotal = Decimal('0')

        for n, row in enumerate(rows, start=1):
            label = f'Item {n}'
            # ── quantity ──
            try:
                qty = int(row['qty'])
            except (TypeError, ValueError):
                raise WalkInError(f'{label}: enter a valid quantity.')
            if qty < 1:
                raise WalkInError(f'{label}: quantity must be at least 1.')

            # ── product (locked while we check + deduct stock) ──
            try:
                product = (Product.objects.select_for_update()
                           .filter(pk=int(row['product_id']), is_active=True).first())
            except (TypeError, ValueError):
                product = None
            if not product:
                raise WalkInError(f'{label}: that product is no longer available.')
            label = f'{product.name}'

            sizes = list(product.sizes.filter(is_active=True))
            size_code = ''
            design = None
            if sizes:
                ps = next((s for s in sizes if s.name == row['size']), None)
                if not ps:
                    raise WalkInError(f'{label}: choose a size.')
                size_code = ps.name
                try:
                    design = (ProductDesign.objects.select_for_update()
                              .filter(pk=int(row['design_id']), product_size=ps, is_active=True).first())
                except (TypeError, ValueError):
                    design = None
                if not design:
                    raise WalkInError(f'{label}: choose a design.')
                default_price = product.get_price_for_size(size_code)
            elif product.direct_designs.filter(is_active=True).exists():
                try:
                    design = (ProductDesign.objects.select_for_update()
                              .filter(pk=int(row['design_id']), parent_product=product, is_active=True).first())
                except (TypeError, ValueError):
                    design = None
                if not design:
                    raise WalkInError(f'{label}: choose a design.')
                default_price = product.price_min
            elif product.has_size_pricing:
                if row['size'] not in ('S', 'M', 'L'):
                    raise WalkInError(f'{label}: choose a size.')
                size_code = row['size']
                default_price = product.get_price_for_size(size_code)
            else:
                default_price = product.price_min

            # ── price (defaults to the shop price, staff can lower/raise it) ──
            if row['price'] == '':
                price = Decimal(default_price)
            else:
                try:
                    price = Decimal(row['price']).quantize(Decimal('0.01'))
                except (InvalidOperation, ValueError):
                    raise WalkInError(f'{label}: enter a valid price.')
            if price < 0 or price > Decimal('1000000'):
                raise WalkInError(f'{label}: enter a valid price.')

            # ── stock ──
            if design:
                if design.stock < qty:
                    raise WalkInError(
                        f'{label} ({design.title or "design"}): only {design.stock} in stock, you entered {qty}.')
                design.deduct_stock(qty)
            else:
                if product.stock < qty:
                    raise WalkInError(f'{label}: only {product.stock} in stock, you entered {qty}.')
                product.stock -= qty
                product.save(update_fields=['stock'])

            OrderItem.objects.create(
                order=order, product=product, product_name=product.name,
                product_price=price, size=size_code,
                design=design, design_name=(design.title if design else ''),
                quantity=qty,
            )
            subtotal += price * qty

        order.subtotal = subtotal
        order.total = subtotal
        order.save(update_fields=['subtotal', 'total', 'updated_at'])
    return order


@staff_required
def walkin_list(request):
    if request.method == 'POST':
        customer_name = (request.POST.get('customer_name') or '').strip()[:200]
        contact = (request.POST.get('contact') or '').strip()[:20]
        rows = _walkin_parse_rows(request.POST)
        try:
            order = _walkin_record_sale(request, customer_name, contact, rows)
        except WalkInError as e:
            messages.error(request, str(e))
            restore = {'customer_name': customer_name, 'contact': contact, 'rows': rows}
        else:
            log_activity(request, 'create', f'Recorded walk-in sale {order.order_number}',
                         resource='Order', resource_label=order.order_number,
                         new_value=f'₱{order.total:,.2f} cash')
            messages.success(request, f'Walk-in sale {order.order_number} recorded: ₱{order.total:,.2f} (cash). Stock updated.')
            return redirect('dashboard:walkin_list')
    else:
        restore = None

    sales = (Order.objects.filter(sales_channel=Order.CHANNEL_WALK_IN)
             .select_related('sold_by').prefetch_related('items').order_by('-created_at'))
    q = (request.GET.get('q') or '').strip()
    date_from = (request.GET.get('from') or '').strip()
    date_to = (request.GET.get('to') or '').strip()
    if q:
        sales = sales.filter(Q(full_name__icontains=q) | Q(phone__icontains=q) | Q(pk__icontains=q.lstrip('LKLlkl-').lstrip('0') or q))
    if date_from:
        sales = sales.filter(created_at__date__gte=date_from)
    if date_to:
        sales = sales.filter(created_at__date__lte=date_to)

    # Quick totals (voided sales are not counted)
    now_local = timezone.localtime()
    live = Order.objects.filter(sales_channel=Order.CHANNEL_WALK_IN).exclude(status='cancelled')
    today_total = live.filter(created_at__date=now_local.date()).aggregate(t=Sum('total'), c=Count('id'))
    month_total = live.filter(created_at__year=now_local.year, created_at__month=now_local.month).aggregate(t=Sum('total'), c=Count('id'))

    paginator = Paginator(sales, 10)
    page_obj = paginator.get_page(request.GET.get('page'))
    return render(request, 'dashboard/walkin/list.html', {
        'sales': page_obj,
        'page_obj': page_obj,
        'q': q, 'date_from': date_from, 'date_to': date_to,
        'catalog': _walkin_catalog(),
        'restore': restore,
        'today_total': today_total['t'] or Decimal('0'),
        'today_count': today_total['c'] or 0,
        'month_total': month_total['t'] or Decimal('0'),
        'month_count': month_total['c'] or 0,
    })


@admin_required
@require_POST
def walkin_void(request, pk):
    """Cancel a walk-in sale entered by mistake: stock goes back on the shelf and
    the sale drops out of Reports. Admin only, and it stays listed as Voided."""
    order = get_object_or_404(Order, pk=pk, sales_channel=Order.CHANNEL_WALK_IN)
    if order.status == 'cancelled':
        messages.info(request, f'Sale {order.order_number} is already voided.')
        return redirect('dashboard:walkin_list')
    with transaction.atomic():
        order.restock_items()
        order.previous_status = order.status
        order.status = 'cancelled'
        order.save(update_fields=['previous_status', 'status', 'updated_at'])
    log_activity(request, 'status_change', f'Walk-in sale {order.order_number} voided',
                 resource='Order', resource_label=order.order_number,
                 previous_value='delivered', new_value='cancelled')
    messages.success(request, f'Walk-in sale {order.order_number} voided. Stock was put back.')
    return redirect('dashboard:walkin_list')


@admin_required
@require_POST
def walkin_restore(request, pk):
    """Cancel a void: the walk-in sale becomes active again, its stock is taken
    out of the shelf again and it shows in Reports again. Admin only. If any
    item no longer has enough stock, nothing is changed."""
    order = get_object_or_404(Order, pk=pk, sales_channel=Order.CHANNEL_WALK_IN)
    if order.status != 'cancelled':
        messages.info(request, f'Sale {order.order_number} is not voided.')
        return redirect('dashboard:walkin_list')

    try:
        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order.pk)
            if locked.status != 'cancelled':
                raise WalkInError('This sale is no longer voided.')

            # Take the stock out again, same way a new walk-in sale does.
            # Any shortage raises WalkInError and rolls everything back.
            for it in locked.items.all():
                qty = it.quantity
                label = it.product_name

                if it.design_id:
                    design = ProductDesign.objects.select_for_update().filter(pk=it.design_id).first()
                    if not design:
                        raise WalkInError(f'{label}: its design no longer exists.')
                    if design.stock < qty:
                        raise WalkInError(
                            f'{label} ({design.title or "design"}): only {design.stock} in stock, needs {qty}.')
                    design.deduct_stock(qty)
                elif it.design_name:
                    # The design was deleted after the sale, so its stock can't be taken out.
                    raise WalkInError(f'{label}: the design "{it.design_name}" no longer exists.')
                else:
                    product = (Product.objects.select_for_update().filter(pk=it.product_id).first()
                               if it.product_id else None)
                    if not product:
                        raise WalkInError(f'{label}: this product no longer exists.')
                    if product.stock < qty:
                        raise WalkInError(f'{label}: only {product.stock} in stock, needs {qty}.')
                    product.stock -= qty
                    product.save(update_fields=['stock'])

            locked.status = 'delivered'     # walk-in sales are completed on the spot
            locked.save(update_fields=['status', 'updated_at'])
    except WalkInError as e:
        messages.error(request, f'Could not cancel the void for {order.order_number}. {e}')
        return redirect('dashboard:walkin_list')

    log_activity(request, 'status_change', f'Walk-in sale {order.order_number} restored (void cancelled)',
                 resource='Order', resource_label=order.order_number,
                 previous_value='cancelled', new_value='delivered')
    messages.success(request, f'Void cancelled. Walk-in sale {order.order_number} is active again and stock was updated.')
    return redirect('dashboard:walkin_list')


# ─── Courier delivery workflow ──────────────────────────────────────────────
@courier_required
def courier_order_list(request):
    """A courier only ever sees orders assigned to them. An admin browsing
    this page sees every order that currently needs a courier action."""
    orders = Order.objects.filter(status__in=['confirmed', 'shipped']).select_related('assigned_courier', 'user')
    if request.user.is_courier_user():
        orders = orders.filter(assigned_courier=request.user)
    orders = orders.prefetch_related('items').order_by('-created_at')
    return render(request, 'dashboard/courier/list.html', {'orders': orders})


@courier_required
def courier_order_detail(request, pk):
    order = get_object_or_404(Order, pk=pk)
    if request.user.is_courier_user() and order.assigned_courier_id != request.user.id:
        messages.error(request, 'This order is not assigned to you.')
        return redirect('dashboard:courier_order_list')

    if request.method == 'POST':
        action = request.POST.get('action')
        old_status = order.status
        if action == 'confirm_pickup':
            proof = request.FILES.get('pickup_proof')
            proof_error = sanitize_image(proof) if proof else None
            if proof_error:
                messages.error(request, proof_error)
                return redirect('dashboard:courier_order_detail', pk=pk)
            try:
                order.confirm_pickup(proof)
            except OrderStatusError as e:
                messages.error(request, str(e))
            else:
                _log_and_notify(
                    request, order, old_status, order.status,
                    note_message=f'Good news! Your order {order.order_number} has been shipped and is on its way.',
                )
                messages.success(request, f'Pickup confirmed — order {order.order_number} is now Shipped.')
        elif action == 'confirm_delivery':
            proof = request.FILES.get('delivery_proof')
            proof_error = sanitize_image(proof) if proof else None
            if proof_error:
                messages.error(request, proof_error)
                return redirect('dashboard:courier_order_detail', pk=pk)
            try:
                order.confirm_delivery(proof)
            except OrderStatusError as e:
                messages.error(request, str(e))
            else:
                _log_and_notify(
                    request, order, old_status, order.status,
                    note_message=f'Your order {order.order_number} has been delivered. Enjoy!',
                )
                messages.success(request, f'Delivery confirmed — order {order.order_number} is now Delivered.')
        return redirect('dashboard:courier_order_detail', pk=pk)

    return render(request, 'dashboard/courier/detail.html', {'order': order})


# ─── Users ──────────────────────────────────────────────────────────────────────
@admin_required
def user_list(request):
    role_order = Case(
        When(role='admin', then=Value(0)),
        When(role='staff', then=Value(1)),
        When(role='customer', then=Value(2)),
        default=Value(3),
        output_field=IntegerField(),
    )
    users = CustomUser.objects.annotate(role_rank=role_order).order_by('role_rank', '-created_at')
    search = request.GET.get('q', '')
    role_filter = request.GET.get('role', '')
    if search:
        users = users.filter(Q(username__icontains=search) | Q(first_name__icontains=search) |
                             Q(last_name__icontains=search) | Q(email__icontains=search))
    if role_filter:
        users = users.filter(role=role_filter)
    paginator = Paginator(users, 15)
    page_obj = paginator.get_page(request.GET.get('page'))
    return render(request, 'dashboard/users/list.html', {
        'users': page_obj,
        'page_obj': page_obj,
        'search': search,
        'role_filter': role_filter,
        'role_choices': CustomUser.ROLE_CHOICES,
    })


@admin_required
def staff_create(request):
    from accounts.forms import StaffCreateForm
    if request.method == 'POST':
        form = StaffCreateForm(request.POST)
        if form.is_valid():
            user = form.save()
            log_activity(request, 'create', f'Created staff account "{user.username}"',
                         resource='User', resource_label=user.username)
            messages.success(request, f'Staff account "{user.username}" was created.')
            return redirect('dashboard:user_list')
    else:
        form = StaffCreateForm()
    return render(request, 'dashboard/users/form.html', {'form': form})


@admin_required
def user_detail(request, pk):
    user = get_object_or_404(CustomUser, pk=pk)
    from orders.models import Order
    all_orders = Order.objects.filter(user=user)
    user_orders = all_orders.order_by('-created_at')[:10]
    order_stats = all_orders.aggregate(
        total_orders=Count('id'),
        completed_orders=Count('id', filter=Q(status='delivered')),
        pending_orders=Count('id', filter=Q(status__in=['pending', 'processing', 'confirmed', 'shipped'])),
        total_spent=Sum('total', filter=Q(status='delivered')),
    )
    return render(request, 'dashboard/users/detail.html', {
        'profile_user': user,
        'user_orders': user_orders,
        'order_stats': order_stats,
    })


@admin_required
def user_toggle_active(request, pk):
    user = get_object_or_404(CustomUser, pk=pk)
    if request.method == 'POST':
        old_active = user.is_active
        user.is_active = not user.is_active
        user.save()
        status = 'activated' if user.is_active else 'deactivated'
        log_activity(request, 'update', f'{status.capitalize()} user "{user.username}"',
                     resource='User', resource_label=user.username,
                     previous_value='Active' if old_active else 'Inactive',
                     new_value='Active' if user.is_active else 'Inactive')
        messages.success(request, f'User {user.username} has been {status}.')
    return redirect('dashboard:user_list')


@admin_required
def user_delete(request, pk):
    user = get_object_or_404(CustomUser, pk=pk)
    if user.pk == request.user.pk:
        messages.error(request, "You can't archive your own account.")
        return redirect('dashboard:user_list')
    if user.is_admin_user():
        remaining_admins = CustomUser.objects.filter(Q(role='admin') | Q(is_superuser=True)).exclude(pk=user.pk).count()
        if remaining_admins == 0:
            messages.error(request, "You can't archive the last remaining admin account.")
            return redirect('dashboard:user_list')
    if request.method == 'POST':
        name = user.username
        role_label = user.get_role_display()
        user.archive(by_user=request.user)
        log_activity(request, 'delete', f'Archived {role_label.lower()} account "{name}"',
                     resource='User', resource_label=name,
                     previous_value=role_label)
        messages.success(request, f'Account "{name}" moved to Archive. You can restore it anytime.')
        return redirect('dashboard:user_list')
    return render(request, 'dashboard/users/confirm_delete.html', {'profile_user': user})


@admin_required
def user_restore(request, pk):
    user = get_object_or_404(CustomUser.all_objects, pk=pk, is_deleted=True)
    if request.method == 'POST':
        user.restore()
        log_activity(request, 'restore', f'Restored account "{user.username}"',
                     resource='User', resource_label=user.username)
        messages.success(request, f'Account "{user.username}" restored.')
    return _archive_redirect('customers' if user.role == 'customer' else 'staff')


@admin_required
def user_delete_permanent(request, pk):
    user = get_object_or_404(CustomUser.all_objects, pk=pk, is_deleted=True)
    if request.method == 'POST':
        username = user.username
        log_activity(request, 'delete', f'Permanently deleted account "{username}"',
                     resource='User', resource_label=username)
        user.delete()
        messages.success(request, f'Account "{username}" permanently deleted.')
    return _archive_redirect('customers' if user.role == 'customer' else 'staff')


# ─── User Manual ────────────────────────────────────────────────────────────────
@staff_required
def user_manual(request):
    """Admin and Staff side user manual. Staff see the staff guide; admins also get the admin-only guide."""
    return render(request, 'dashboard/manual.html')


# ─── Archive ────────────────────────────────────────────────────────────────────
@admin_required
def archive(request):
    tab = request.GET.get('tab', 'products')
    products = Product.all_objects.filter(is_deleted=True).select_related('deleted_by', 'category').order_by('-deleted_at')
    categories = Category.all_objects.filter(is_deleted=True).select_related('deleted_by').order_by('-deleted_at')
    customers = CustomUser.all_objects.filter(is_deleted=True, role='customer').select_related('deleted_by').order_by('-deleted_at')
    staff = CustomUser.all_objects.filter(is_deleted=True).exclude(role='customer').select_related('deleted_by').order_by('-deleted_at')
    videos = LivelihoodVideo.all_objects.filter(is_deleted=True).select_related('deleted_by').order_by('-deleted_at')
    contact_messages = ContactMessage.all_objects.filter(is_deleted=True).select_related('deleted_by').order_by('-deleted_at')
    from reviews.models import Review
    hidden_reviews = Review.all_objects.filter(is_deleted=True).select_related('product', 'user', 'deleted_by').order_by('-deleted_at')
    return render(request, 'dashboard/archive/list.html', {
        'tab': tab,
        'products': products,
        'categories': categories,
        'customers': customers,
        'staff': staff,
        'videos': videos,
        'contact_messages': contact_messages,
        'hidden_reviews': hidden_reviews,
        'counts': {
            'products': products.count(),
            'categories': categories.count(),
            'customers': customers.count(),
            'staff': staff.count(),
            'videos': videos.count(),
            'messages': contact_messages.count(),
            'reviews': hidden_reviews.count(),
        },
    })


# ─── Activity Log ───────────────────────────────────────────────────────────────
def _format_duration(td):
    """Human-friendly duration string, e.g. '2 min', '1h 14m', '3d 2h'."""
    if td is None:
        return None
    total_seconds = int(td.total_seconds())
    if total_seconds < 60:
        return f'{max(total_seconds, 0)}s'
    minutes = total_seconds // 60
    if minutes < 60:
        return f'{minutes} min'
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f'{hours}h {minutes}m' if minutes else f'{hours}h'
    days, hours = divmod(hours, 24)
    return f'{days}d {hours}h' if hours else f'{days}d'


def _build_activity_sessions(logs):
    """
    Groups a chronological (ascending) iterable of ActivityLog rows into one
    "session" per staff login: a session starts at 'login', ends at the next
    'logout' for that same username, and collects every action performed
    in between. This turns the old one-row-per-event log into one card per
    login session, with the individual actions nested inside it.

    Sessions with no matching login (actions/logout that started before the
    filtered window) and sessions with no matching logout yet (still signed
    in) are both included.
    """
    open_sessions = {}   # username -> in-progress session dict
    sessions = []

    def new_session(log, login_time=None, logout_time=None):
        return {
            'username': log.username,
            'role': log.role,
            'user_id': log.user_id,
            'login_time': login_time,
            'login_log_id': log.id if login_time else None,
            'logout_time': logout_time,
            'logout_log_id': log.id if logout_time else None,
            'ip': log.ip_address,
            'actions': [],
        }

    for log in logs:
        key = log.username or f'user_{log.user_id}'
        if log.action == 'login':
            # Previous session for this user never saw a logout (e.g. browser
            # closed) — close it out as-is before starting the new one.
            if key in open_sessions:
                sessions.append(open_sessions.pop(key))
            open_sessions[key] = new_session(log, login_time=log.timestamp)
        elif log.action == 'logout':
            sess = open_sessions.pop(key, None) or new_session(log)
            sess['logout_time'] = log.timestamp
            sess['logout_log_id'] = log.id
            sess['ip'] = log.ip_address
            sessions.append(sess)
        else:
            sess = open_sessions.setdefault(key, new_session(log))
            sess['actions'].append(log)
            sess['ip'] = log.ip_address

    # Anything still open means that staff member hasn't logged out yet.
    sessions.extend(open_sessions.values())

    for s in sessions:
        s['actions'].sort(key=lambda a: a.timestamp, reverse=True)
        s['action_count'] = len(s['actions'])
        # A session card links to *some* real ActivityLog row for its
        # "view details" button — prefer the login event, then the most
        # recent action, then the logout event.
        s['detail_log_id'] = (
            s['login_log_id'] or (s['actions'][0].id if s['actions'] else None) or s['logout_log_id']
        )
        if s['login_time'] and s['logout_time']:
            s['duration_display'] = _format_duration(s['logout_time'] - s['login_time'])
        elif s['login_time'] and not s['logout_time']:
            s['duration_display'] = _format_duration(timezone.now() - s['login_time'])
        else:
            s['duration_display'] = None
        if s['login_time']:
            s['sort_time'] = s['login_time']
        elif s['actions']:
            s['sort_time'] = s['actions'][-1].timestamp  # actions are desc-sorted; [-1] is earliest
        else:
            s['sort_time'] = s['logout_time']

    sessions.sort(key=lambda s: s['sort_time'], reverse=True)
    return sessions


@admin_required
def activity_log(request):
    STAFF_ROLES = ['admin', 'staff']

    search = request.GET.get('q', '')
    staff_filter = request.GET.get('staff', '')
    action_filter = request.GET.get('action', '')
    date_from = request.GET.get('from', '')
    date_to = request.GET.get('to', '')

    # This page is the STAFF activity log — customer logins/actions are
    # tracked elsewhere and shouldn't clutter it, so every query below is
    # scoped to staff/admin accounts only.
    staff_usernames = set(
        CustomUser.objects.filter(role__in=STAFF_ROLES).values_list('username', flat=True)
    )

    base_qs = ActivityLog.objects.filter(Q(role__in=STAFF_ROLES) | Q(username__in=staff_usernames))
    if date_from:
        base_qs = base_qs.filter(timestamp__date__gte=date_from)
    if date_to:
        base_qs = base_qs.filter(timestamp__date__lte=date_to)

    # Failed logins have no reliable staff account (the username may not
    # even exist), so they're tracked separately rather than folded into a
    # session card. Still restricted to attempts against known staff
    # usernames, to keep this page staff-only.
    failed_logins = base_qs.filter(action='login_failed')
    if search:
        failed_logins = failed_logins.filter(Q(username__icontains=search) | Q(ip_address__icontains=search))
    failed_qs = failed_logins.order_by('-timestamp')
    failed_total = failed_qs.count()
    failed_page_obj = Paginator(failed_qs, 3).get_page(request.GET.get('fpage'))
    failed_logins = list(failed_page_obj.object_list)

    # Attach the matching account (if the attempted username/email exists) and a
    # friendly network label to each row, for the Failed Login Attempts table.
    import ipaddress
    _names = {f.username.lower() for f in failed_logins if f.username}
    _accounts = {}
    if _names:
        for u in CustomUser.objects.filter(Q(username__in=_names) | Q(email__in=_names)):
            _accounts.setdefault(u.username.lower(), u)
            if u.email:
                _accounts.setdefault(u.email.lower(), u)
    for f in failed_logins:
        f.matched_user = _accounts.get((f.username or '').lower())
        label = ''
        if f.ip_address:
            try:
                ip = ipaddress.ip_address(f.ip_address)
                label = 'Localhost' if ip.is_loopback else ('Local Network' if ip.is_private else 'Internet')
            except ValueError:
                label = ''
        f.ip_label = label

    session_logs = base_qs.exclude(action='login_failed')
    if staff_filter:
        session_logs = session_logs.filter(username=staff_filter)
    if search:
        session_logs = session_logs.filter(
            Q(username__icontains=search) | Q(description__icontains=search) | Q(ip_address__icontains=search)
        )

    sessions = _build_activity_sessions(session_logs.order_by('timestamp'))

    if action_filter:
        sessions = [s for s in sessions if any(a.action == action_filter for a in s['actions'])]

    # Group sessions by user so the main list shows one card per staff
    # member (not one card per login session) — clicking a card opens
    # that user's full history via activity_log_user.
    user_groups = {}
    for s in sessions:
        key = s['username'] or f"user_{s['user_id']}"
        g = user_groups.setdefault(key, {
            'username': s['username'],
            'role': s['role'],
            'user_id': s['user_id'],
            'session_count': 0,
            'action_count': 0,
            'is_active_now': False,
            'latest_sort_time': s['sort_time'],
            'latest_session': s,
        })
        g['session_count'] += 1
        g['action_count'] += s['action_count']
        if s['logout_time'] is None and s['login_time']:
            g['is_active_now'] = True
        if s['sort_time'] and (not g['latest_sort_time'] or s['sort_time'] > g['latest_sort_time']):
            g['latest_sort_time'] = s['sort_time']
            g['latest_session'] = s

    user_rows = sorted(user_groups.values(), key=lambda g: g['latest_sort_time'] or timezone.now(), reverse=True)

    today = timezone.localdate()
    stats = {
        'total_sessions': len(sessions),
        'sessions_today': sum(1 for s in sessions if s['login_time'] and s['login_time'].date() == today),
        'active_now': sum(1 for s in sessions if s['logout_time'] is None),
        'failed_today': base_qs.filter(action='login_failed', timestamp__date=today).count(),
    }

    staff_choices = list(
        ActivityLog.objects.filter(Q(role__in=STAFF_ROLES) | Q(username__in=staff_usernames))
        .exclude(username='').values_list('username', flat=True).distinct().order_by('username')
    )

    paginator = Paginator(user_rows, 10)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'dashboard/activity/list.html', {
        'user_rows': page_obj,
        'page_obj': page_obj,
        'failed_logins': failed_logins,
        'failed_total': failed_total,
        'failed_page_obj': failed_page_obj,
        'search': search,
        'staff_filter': staff_filter,
        'action_filter': action_filter,
        'date_from': date_from,
        'date_to': date_to,
        'action_choices': [c for c in ActivityLog.ACTION_CHOICES if c[0] not in ('login', 'logout', 'login_failed')],
        'staff_choices': staff_choices,
        'stats': stats,
    })


@admin_required
@throttle(_export_throttle_key, EXPORT_MAX_PER_HOUR)
def activity_log_export_csv(request):
    STAFF_ROLES = ['admin', 'staff']
    staff_usernames = set(
        CustomUser.objects.filter(role__in=STAFF_ROLES).values_list('username', flat=True)
    )
    logs = ActivityLog.objects.filter(
        Q(role__in=STAFF_ROLES) | Q(username__in=staff_usernames)
    ).order_by('-timestamp')

    search = request.GET.get('q', '')
    staff_filter = request.GET.get('staff', '')
    action_filter = request.GET.get('action', '')
    date_from = request.GET.get('from', '')
    date_to = request.GET.get('to', '')
    if search:
        logs = logs.filter(Q(username__icontains=search) | Q(description__icontains=search) |
                            Q(ip_address__icontains=search))
    if staff_filter:
        logs = logs.filter(username=staff_filter)
    if action_filter:
        logs = logs.filter(action=action_filter)
    if date_from:
        logs = logs.filter(timestamp__date__gte=date_from)
    if date_to:
        logs = logs.filter(timestamp__date__lte=date_to)

    response = HttpResponse(content_type='text/csv')
    now = timezone.now()
    response['Content-Disposition'] = f'attachment; filename="Likhalaya_ActivityLog_{now.strftime("%Y%m%d")}.csv"'
    writer = csv.writer(response)
    writer.writerow(['Timestamp', 'User', 'Role', 'Action', 'Description', 'Resource', 'Previous Value',
                      'New Value', 'Status', 'IP Address'])
    for log in logs:
        writer.writerow([
            timezone.localtime(log.timestamp).strftime('%Y-%m-%d %H:%M:%S'),
            log.username, log.role, log.get_action_display(), log.description,
            f'{log.resource} — {log.resource_label}'.strip(' —') if (log.resource or log.resource_label) else '',
            log.previous_value, log.new_value, log.get_status_display(), log.ip_address or '',
        ])
    return response


@admin_required
def activity_log_detail(request, pk):
    STAFF_ROLES = ['admin', 'staff']
    staff_usernames = set(
        CustomUser.objects.filter(role__in=STAFF_ROLES).values_list('username', flat=True)
    )
    log = get_object_or_404(
        ActivityLog.objects.filter(Q(role__in=STAFF_ROLES) | Q(username__in=staff_usernames)),
        pk=pk,
    )

    # Multi-field updates (e.g. category/product edits) are stored as
    # "Field: old → new; Field2: old2 → new2" in previous_value. Split
    # that into individual rows here so the template can render a clean
    # list instead of one long wrapped string.
    field_changes = []
    if log.previous_value and ': ' in log.previous_value and ' → ' in log.previous_value:
        parts = [p.strip() for p in log.previous_value.split('; ') if p.strip()]
        all_parsed = True
        for part in parts:
            if ': ' not in part or ' → ' not in part:
                all_parsed = False
                break
            label, rest = part.split(': ', 1)
            old_val, new_val = rest.split(' → ', 1)
            field_changes.append({'label': label, 'old': old_val, 'new': new_val})
        if not all_parsed:
            field_changes = []

    # For image fields, resolve the stored filenames into actual media
    # URLs (based on which resource logged the change) so the detail
    # page can render thumbnails instead of just the filename text.
    image_folder = {'Product': 'products/', 'Category': 'categories/'}.get(log.resource)
    if image_folder:
        for change in field_changes:
            if change['label'] == 'Image':
                if change['old'] and change['old'] != '(none)':
                    change['old_url'] = settings.MEDIA_URL + image_folder + change['old']
                if change['new'] and change['new'] != '(none)':
                    change['new_url'] = settings.MEDIA_URL + image_folder + change['new']

    return render(request, 'dashboard/activity/detail.html', {'log': log, 'field_changes': field_changes})


@admin_required
def activity_log_user(request, username):
    """
    Full activity history for a single staff member, reached by clicking
    their name on the main Activity Log page (opens in a new window).
    Every row here links through to activity_log_detail for that entry.
    """
    STAFF_ROLES = ['admin', 'staff']
    staff_usernames = set(
        CustomUser.objects.filter(role__in=STAFF_ROLES).values_list('username', flat=True)
    )
    all_logs = ActivityLog.objects.filter(
        Q(role__in=STAFF_ROLES) | Q(username__in=staff_usernames),
        username=username,
    ).order_by('-timestamp')

    latest = all_logs.first()

    logs = all_logs
    search = request.GET.get('q', '')
    action_filter = request.GET.get('action', '')
    status_filter = request.GET.get('status', '')
    date_from = request.GET.get('from', '')
    date_to = request.GET.get('to', '')

    if search:
        logs = logs.filter(Q(description__icontains=search) | Q(resource_label__icontains=search) | Q(resource__icontains=search))
    if action_filter:
        logs = logs.filter(action=action_filter)
    if status_filter:
        logs = logs.filter(status=status_filter)
    if date_from:
        logs = logs.filter(timestamp__date__gte=date_from)
    if date_to:
        logs = logs.filter(timestamp__date__lte=date_to)

    stats = all_logs.aggregate(
        total=Count('id'),
        successful=Count('id', filter=Q(status='success')),
        failed=Count('id', filter=Q(status='failed')),
        logins=Count('id', filter=Q(action='login')),
        updates=Count('id', filter=Q(action='update')),
        orders_processed=Count('id', filter=Q(resource='Order')),
    )

    paginator = Paginator(logs, 15)
    page_obj = paginator.get_page(request.GET.get('page'))

    # Day-group labels ("Today" / "Yesterday" / date) for the timeline view —
    # computed here since Django templates can't do "yesterday" comparisons.
    today = timezone.localdate()
    yesterday = today - timedelta(days=1)
    for log in page_obj:
        log_date = timezone.localtime(log.timestamp).date()
        if log_date == today:
            log.day_label = 'Today'
        elif log_date == yesterday:
            log.day_label = 'Yesterday'
        else:
            log.day_label = log_date.strftime('%B %d, %Y')

    return render(request, 'dashboard/activity/user_list.html', {
        'username': username,
        'role': latest.role if latest else '',
        'last_active': latest.timestamp if latest else None,
        'logs': page_obj,
        'page_obj': page_obj,
        'search': search,
        'action_filter': action_filter,
        'status_filter': status_filter,
        'date_from': date_from,
        'date_to': date_to,
        'action_choices': [c for c in ActivityLog.ACTION_CHOICES if c[0] != 'login_failed'],
        'status_choices': ActivityLog.STATUS_CHOICES,
        'total_count': logs.count(),
        'stats': stats,
    })


# ─── Categories ─────────────────────────────────────────────────────────────────
OTHERS_CATEGORY_NAME = 'Others'


def get_others_category():
    """Return the catch-all "Others" category, creating (or un-archiving) it if needed."""
    cat = Category.all_objects.filter(name__iexact=OTHERS_CATEGORY_NAME).first()
    if cat is None:
        return Category.all_objects.create(
            name=OTHERS_CATEGORY_NAME,
            description='Products that do not fit any other category.',
            order=9999,
        )
    if cat.is_deleted:
        cat.restore()
    return cat


# ── Partners (admin only) ────────────────────────────────────────────────

def _flash_form_errors(request, form):
    for field, errs in form.errors.items():
        label = form.fields[field].label if field in form.fields else ''
        for err in errs:
            messages.error(request, f'{label}: {err}' if label else str(err))


@admin_required
def partner_list(request):
    q = request.GET.get('q', '').strip()
    partners = Partner.objects.annotate(product_count=Count('products')).order_by('-is_active', 'name')
    if q:
        partners = partners.filter(
            Q(name__icontains=q) | Q(contact_person__icontains=q) | Q(email__icontains=q)
        )
    return render(request, 'dashboard/partners/list.html', {
        'partners': partners,
        'q': q,
        'partner_types': Partner._meta.get_field('partnership_type').choices,
        'open_add': request.GET.get('add') == '1',
    })


@admin_required
def partner_create(request):
    if request.method == 'POST':
        form = PartnerForm(request.POST)
        if form.is_valid():
            partner = form.save()
            log_activity(request, 'create', f'Added partner "{partner.name}"',
                         resource='Partner', resource_label=partner.name)
            messages.success(request, f'Partner "{partner.name}" added. You can now pick it as the owner when adding or editing a product.')
        else:
            _flash_form_errors(request, form)
    return redirect('dashboard:partner_list')


@admin_required
def partner_edit(request, pk):
    partner = get_object_or_404(Partner, pk=pk)
    if request.method == 'POST':
        old_name = partner.name
        form = PartnerForm(request.POST, instance=partner)
        if form.is_valid():
            partner = form.save()
            log_activity(request, 'update', f'Updated partner "{partner.name}"',
                         resource='Partner', resource_label=partner.name,
                         previous_value=old_name, new_value=partner.name)
            messages.success(request, f'Partner "{partner.name}" updated.')
        else:
            _flash_form_errors(request, form)
    return redirect('dashboard:partner_list')


@admin_required
def partner_toggle(request, pk):
    partner = get_object_or_404(Partner, pk=pk)
    if request.method == 'POST':
        partner.is_active = not partner.is_active
        partner.save(update_fields=['is_active'])
        state = 'activated' if partner.is_active else 'deactivated'
        log_activity(request, 'update', f'Partner "{partner.name}" {state}',
                     resource='Partner', resource_label=partner.name,
                     new_value='Active' if partner.is_active else 'Inactive')
        messages.success(request, f'Partner "{partner.name}" {state}.')
    return redirect('dashboard:partner_list')


@admin_required
def partner_delete(request, pk):
    partner = get_object_or_404(Partner, pk=pk)
    if request.method == 'POST':
        # all_objects: archived products still belong to the partner.
        if Product.all_objects.filter(partner=partner).exists():
            messages.error(request, f'"{partner.name}" still has products, so it cannot be deleted. Deactivate it instead.')
        else:
            name = partner.name
            partner.delete()
            log_activity(request, 'delete', f'Deleted partner "{name}"',
                         resource='Partner', resource_label=name)
            messages.success(request, f'Partner "{name}" deleted.')
    return redirect('dashboard:partner_list')


@staff_required
def category_list(request):
    get_others_category()
    cats = Category.objects.annotate(product_count=Count('products')).order_by('order', 'name')
    return render(request, 'dashboard/categories/list.html', {'categories': cats})


@admin_required
def category_create(request):
    from store.forms import CategoryForm
    if request.method == 'POST':
        form = CategoryForm(request.POST, request.FILES)
        if form.is_valid():
            cat = form.save()
            log_activity(request, 'create', f'Created category "{cat.name}"',
                         resource='Category', resource_label=cat.name)
            messages.success(request, 'Category created.')
            return redirect('dashboard:category_list')
    else:
        form = CategoryForm()
    return render(request, 'dashboard/categories/form.html', {'form': form, 'title': 'Add Category'})


@staff_required
def category_edit(request, pk):
    from store.forms import CategoryForm
    cat = get_object_or_404(Category, pk=pk)
    if request.method == 'POST':
        # Snapshot every trackable field before the form overwrites them,
        # so the activity log can report whichever ones actually changed
        # (name, description, order, active status, or the image).
        old_values = {
            'name': cat.name,
            'description': cat.description,
            'order': cat.order,
            'is_active': cat.is_active,
            'image': cat.image.name if cat.image else '',
        }
        form = CategoryForm(request.POST, request.FILES, instance=cat)
        if form.is_valid():
            form.save()

            new_values = {
                'name': cat.name,
                'description': cat.description,
                'order': cat.order,
                'is_active': cat.is_active,
                'image': cat.image.name if cat.image else '',
            }

            field_labels = {
                'name': 'Name',
                'description': 'Description',
                'order': 'Order',
                'is_active': 'Active status',
                'image': 'Image',
            }

            changes = []
            for field, old_val in old_values.items():
                new_val = new_values[field]
                if old_val != new_val:
                    if field == 'image':
                        old_display = old_val.rsplit('/', 1)[-1] if old_val else '(none)'
                        new_display = new_val.rsplit('/', 1)[-1] if new_val else '(none)'
                    elif field == 'description':
                        old_display = old_val or '(empty)'
                        new_display = new_val or '(empty)'
                    elif field == 'is_active':
                        old_display = 'On' if old_val else 'Off'
                        new_display = 'On' if new_val else 'Off'
                    else:
                        old_display = old_val
                        new_display = new_val
                    changes.append(f'{field_labels[field]}: {old_display} → {new_display}')

            previous_value = '; '.join(changes) if changes else 'No fields changed'
            new_value = f'{len(changes)} field(s) updated' if changes else 'No fields changed'

            log_activity(request, 'update', f'Updated category "{cat.name}"',
                         resource='Category', resource_label=cat.name,
                         previous_value=previous_value, new_value=new_value)
            messages.success(request, 'Category updated.')
            return redirect('dashboard:category_list')
    else:
        form = CategoryForm(instance=cat)
    return render(request, 'dashboard/categories/form.html', {'form': form, 'title': 'Edit Category', 'category': cat})


@admin_required
def category_delete(request, pk):
    cat = get_object_or_404(Category, pk=pk)
    if cat.name.strip().lower() == OTHERS_CATEGORY_NAME.lower():
        messages.error(request, 'The "Others" category cannot be archived. Products from deleted categories are moved there.')
        return redirect('dashboard:category_list')
    if request.method == 'POST':
        cat_name = cat.name
        with transaction.atomic():
            others = get_others_category()
            moved = Product.all_objects.filter(category=cat).update(category=others)
            cat.archive(by_user=request.user)
        log_activity(request, 'delete', f'Archived category "{cat_name}"',
                     resource='Category', resource_label=cat_name,
                     previous_value=cat_name)
        if moved:
            messages.success(request, f'Category "{cat_name}" moved to Archive. Its {moved} product(s) were moved to "{others.name}".')
        else:
            messages.success(request, f'Category "{cat_name}" moved to Archive. You can restore it anytime.')
        return redirect('dashboard:category_list')
    return render(request, 'dashboard/categories/confirm_delete.html', {'category': cat})


@admin_required
def category_restore(request, pk):
    cat = get_object_or_404(Category.all_objects, pk=pk, is_deleted=True)
    if request.method == 'POST':
        cat.restore()
        log_activity(request, 'restore', f'Restored category "{cat.name}"',
                     resource='Category', resource_label=cat.name)
        messages.success(request, f'Category "{cat.name}" restored.')
    return _archive_redirect('categories')


@admin_required
def category_delete_permanent(request, pk):
    cat = get_object_or_404(Category.all_objects, pk=pk, is_deleted=True)
    if request.method == 'POST':
        name = cat.name
        log_activity(request, 'delete', f'Permanently deleted category "{name}"',
                     resource='Category', resource_label=name)
        cat.delete()
        messages.success(request, f'Category "{name}" permanently deleted.')
    return _archive_redirect('categories')


# ─── Reports ────────────────────────────────────────────────────────────────
# ─── PDL Financial Reports ──────────────────────────────────────────────────
#
# Business rule (confirmed): PDL sharing is based on PRODUCT INCOME
# (Order.subtotal) only. Shipping fees (Order.shipping_fee) are always
# reported separately and never enter the PDL calculation. The system
# CALCULATES and REPORTS the PDL Share Amount only — actual distribution to
# individual PDLs is handled manually by the client, outside this system.
#
# Revenue recognition: an order counts toward a given month if its
# delivery_confirmed_at falls in that month. A small number of legacy
# delivered orders have a NULL delivery_confirmed_at (see audit — a since-
# patched API endpoint used to bypass Order.confirm_delivery()); those fall
# back to created_at so they aren't silently dropped from every report, and
# the count of such orders is surfaced in the UI as a data-quality note
# rather than blended in silently.

def _delivered_orders_for_month(year, month):
    """Delivered orders recognized as revenue for the given year/month."""
    return (Order.objects.filter(status='delivered')
            .annotate(revenue_date=Coalesce('delivery_confirmed_at', 'created_at'))
            .filter(revenue_date__year=year, revenue_date__month=month))


def _channel_breakdown(orders_qs):
    """Website vs Walk-in totals for a queryset of delivered orders. Both
    channels are always listed (zeros when empty) so the report layout is stable."""
    found = {r['sales_channel']: r for r in orders_qs.values('sales_channel').annotate(
        product_income=Sum('subtotal'), shipping_income=Sum('shipping_fee'),
        total=Sum('total'), orders=Count('id'))}
    rows = []
    for key, label in Order.CHANNEL_CHOICES:
        r = found.get(key, {})
        rows.append({
            'channel': key, 'label': label,
            'orders': r.get('orders') or 0,
            'product_income': r.get('product_income') or Decimal('0'),
            'shipping_income': r.get('shipping_income') or Decimal('0'),
            'total': r.get('total') or Decimal('0'),
        })
    return rows


def _financial_summary(year, month):
    orders_qs = _delivered_orders_for_month(year, month)
    agg = orders_qs.aggregate(
        product_income=Sum('subtotal'),
        shipping_income=Sum('shipping_fee'),
        gross_total=Sum('total'),
        order_count=Count('id'),
    )
    payment_breakdown = list(
        orders_qs.values('payment_method')
        .annotate(
            product_income=Sum('subtotal'),
            shipping_income=Sum('shipping_fee'),
            total=Sum('total'),
            orders=Count('id'),
        )
        .order_by('payment_method')
    )
    payment_display = Order.PAYMENT_LABELS
    for row in payment_breakdown:
        row['payment_method_label'] = payment_display.get(row['payment_method'], row['payment_method'])

    return {
        'channel_breakdown': _channel_breakdown(orders_qs),
        'product_income': agg['product_income'] or Decimal('0'),
        'shipping_income': agg['shipping_income'] or Decimal('0'),
        'gross_total': agg['gross_total'] or Decimal('0'),
        'order_count': agg['order_count'] or 0,
        'payment_breakdown': payment_breakdown,
        'legacy_fallback_count': orders_qs.filter(delivery_confirmed_at__isnull=True).count(),
        'orders_qs': orders_qs,
    }


def _pdl_calculation(year, month, product_income):
    """Net Product Income for a month. If the month has already been
    finalized, returns the locked snapshot instead of recomputing — a
    finalized month's figures never silently drift because an expense was
    approved afterwards."""
    period = MonthlyPeriod.objects.filter(year=year, month=month).first()

    if period and period.is_finalized:
        return {
            'period': period,
            'approved_expenses': period.locked_approved_expenses or Decimal('0'),
            'net_product_income': period.locked_net_product_income or Decimal('0'),
            'is_locked': True,
        }

    approved_expenses = Decimal('0')
    if period:
        approved_expenses = period.expenses.filter(is_approved=True).aggregate(
            t=Sum('amount')
        )['t'] or Decimal('0')

    net_product_income = product_income - approved_expenses

    return {
        'period': period,
        'approved_expenses': approved_expenses,
        'net_product_income': net_product_income,
        'is_locked': False,
    }


def _available_report_years():
    years = set(
        Order.objects.filter(status='delivered')
        .annotate(revenue_date=Coalesce('delivery_confirmed_at', 'created_at'))
        .annotate(y=ExtractYear('revenue_date'))
        .values_list('y', flat=True)
        .distinct()
    )
    years.add(timezone.now().year)
    return sorted(years, reverse=True)


def _resolve_selected_period(request):
    now = timezone.now()
    try:
        year = int(request.GET.get('year') or request.POST.get('year') or now.year)
    except (TypeError, ValueError):
        year = now.year
    try:
        month = int(request.GET.get('month') or request.POST.get('month') or now.month)
    except (TypeError, ValueError):
        month = now.month
    if month < 1 or month > 12:
        month = now.month
    return year, month


def _reports_redirect_url(year, month):
    return f"{reverse('dashboard:reports')}?year={year}&month={month}"


@staff_required
def reports(request):
    now = timezone.now()
    available_years = _available_report_years()
    selected_year, selected_month = _resolve_selected_period(request)
    if selected_year not in available_years:
        available_years = sorted(set(available_years + [selected_year]), reverse=True)
    # Monthly / Yearly switch. Monthly shows one month broken down by week;
    # Yearly shows the whole year broken down by month.
    view_mode = 'year' if (request.GET.get('view') or request.POST.get('view')) == 'year' else 'month'
    month_label = date(selected_year, selected_month, 1).strftime('%B %Y')
    period_label = str(selected_year) if view_mode == 'year' else month_label

    financials = _financial_summary(selected_year, selected_month)
    pdl = _pdl_calculation(selected_year, selected_month, financials['product_income'])
    monthly_period = pdl['period']
    expenses = monthly_period.expenses.all() if monthly_period else Expense.objects.none()

    gcash_row = next((r for r in financials['payment_breakdown'] if r['payment_method'] == 'gcash'), None)
    cod_row = next((r for r in financials['payment_breakdown'] if r['payment_method'] == 'cod'), None)
    gcash_product_income = gcash_row['product_income'] if gcash_row else Decimal('0')
    cod_product_income = cod_row['product_income'] if cod_row else Decimal('0')

    # ── Income by Partner: the same delivered orders as "Income by Payment
    # Method", split by who owns each product (ours vs. each partner).
    # Items of a product that was later permanently deleted can no longer be
    # traced to a partner, so they fall under "ours".
    _inc_money = DecimalField(max_digits=14, decimal_places=2)
    _inc_rows = {
        (r['product__partner__name'] or ''): r
        for r in (OrderItem.objects.filter(order__in=financials['orders_qs'].values('pk'))
                  .values('product__partner__name')
                  .annotate(income=Sum(ExpressionWrapper(F('product_price') * F('quantity'),
                                                         output_field=_inc_money)),
                            units=Sum('quantity'),
                            orders=Count('order', distinct=True)))
    }
    income_by_partner = [{'label': 'Likhalaya (ours)', 'is_partner': False, 'is_active': True,
                          **{k: _inc_rows.get('', {}).get(k) or 0 for k in ('income', 'units', 'orders')}}]
    for _pt in Partner.objects.order_by('name'):
        _r = _inc_rows.get(_pt.name, {})
        if not _pt.is_active and not _r.get('units'):
            continue
        income_by_partner.append({'label': _pt.name, 'is_partner': True, 'is_active': _pt.is_active,
                                  **{k: _r.get(k) or 0 for k in ('income', 'units', 'orders')}})
    _inc_total = sum((r['income'] for r in income_by_partner), Decimal('0'))
    for r in income_by_partner:
        r['share'] = (r['income'] * 100 / _inc_total) if _inc_total else 0
    income_by_partner_total = {
        'income': _inc_total,
        'units': sum(r['units'] for r in income_by_partner),
    }

    # ── Secondary "Sales Analytics" section — order activity within the
    # selected period, scoped by created_at (when the order was placed).
    # EXCEPT anything that says "Delivered": that is counted by the date it
    # was delivered (same rule as the revenue figures above).
    orders_created_qs = Order.objects.filter(created_at__year=selected_year)
    if view_mode == 'month':
        orders_created_qs = orders_created_qs.filter(created_at__month=selected_month)

    # Delivered orders recognized in the selected period (by delivery date).
    if view_mode == 'year':
        _delivered_qs = (Order.objects.filter(status='delivered')
                         .annotate(revenue_date=Coalesce('delivery_confirmed_at', 'created_at'))
                         .filter(revenue_date__year=selected_year))
    else:
        _delivered_qs = financials['orders_qs']

    # Every status is listed (in workflow order), even when it has 0 orders this month.
    # Order Value = product subtotal only (shipping fees are not included).
    # Walk-in (in-store) sales get their own row, so the status rows below
    # count website orders only.
    _status_rows = {r['status']: r for r in orders_created_qs
                    .exclude(sales_channel=Order.CHANNEL_WALK_IN)
                    .values('status').annotate(count=Count('id'), revenue=Sum('subtotal'))}
    sales_by_status = [
        {'status': key, 'label': label,
         'count': _status_rows.get(key, {}).get('count', 0),
         'revenue': _status_rows.get(key, {}).get('revenue') or 0}
        for key, label in Order.STATUS_CHOICES
    ]
    # The Delivered row uses the delivery date instead of the order date
    # (website orders only; walk-ins are shown in their own row).
    for r in sales_by_status:
        if r['status'] == 'delivered':
            d = _delivered_qs.exclude(sales_channel=Order.CHANNEL_WALK_IN).aggregate(c=Count('id'), v=Sum('subtotal'))
            r['count'] = d['c'] or 0
            r['revenue'] = d['v'] or 0
    # Walk-in row, placed right after Delivered (counted by sale date, voided ones excluded).
    _walkin = _delivered_qs.filter(sales_channel=Order.CHANNEL_WALK_IN).aggregate(c=Count('id'), v=Sum('subtotal'))
    _delivered_pos = next((i for i, r in enumerate(sales_by_status) if r['status'] == 'delivered'),
                          len(sales_by_status) - 1)
    sales_by_status.insert(_delivered_pos + 1, {
        'status': 'walk_in', 'label': 'Walk-in',
        'count': _walkin['c'] or 0, 'revenue': _walkin['v'] or 0,
    })
    sales_total_orders = sum(r['count'] for r in sales_by_status)

    # Top products: only delivered orders, counted by delivery date.
    top_items_qs = OrderItem.objects.filter(order__in=_delivered_qs.values('pk'))
    top_products = (top_items_qs.values('product_name')
                    .annotate(units=Sum('quantity'),
                              revenue=Sum(ExpressionWrapper(
                                  F('product_price') * F('quantity'),
                                  output_field=DecimalField(max_digits=14, decimal_places=2))),
                              # website vs walk-in split
                              web_units=Sum('quantity', filter=~Q(order__sales_channel=Order.CHANNEL_WALK_IN)),
                              walkin_units=Sum('quantity', filter=Q(order__sales_channel=Order.CHANNEL_WALK_IN)),
                              web_revenue=Sum(ExpressionWrapper(
                                  F('product_price') * F('quantity'),
                                  output_field=DecimalField(max_digits=14, decimal_places=2)),
                                  filter=~Q(order__sales_channel=Order.CHANNEL_WALK_IN)),
                              walkin_revenue=Sum(ExpressionWrapper(
                                  F('product_price') * F('quantity'),
                                  output_field=DecimalField(max_digits=14, decimal_places=2)),
                                  filter=Q(order__sales_channel=Order.CHANNEL_WALK_IN)),
                              # flags so the report can show whether the product / its
                              # category has since been deleted
                              n_items=Count('id'),
                              n_product_gone=Count('id', filter=Q(product__isnull=True)),
                              n_product_archived=Count('id', filter=Q(product__is_deleted=True)),
                              n_category_archived=Count('id', filter=Q(product__category__is_deleted=True)))
                    .order_by('-units'))
    top_products = list(top_products)
    for tp in top_products:
        tp['web_units'] = tp['web_units'] or 0
        tp['walkin_units'] = tp['walkin_units'] or 0
        tp['web_revenue'] = tp['web_revenue'] or Decimal('0')
        tp['walkin_revenue'] = tp['walkin_revenue'] or Decimal('0')
        # permanently deleted (row gone) or moved to Archive
        tp['product_deleted'] = tp['n_product_gone'] == tp['n_items'] or tp['n_product_archived'] > 0
        tp['product_deleted_permanent'] = tp['n_product_gone'] == tp['n_items']
        tp['category_deleted'] = tp['n_category_archived'] > 0

    # Also list every other active product that had no delivered sales in
    # this period, with 0 units and ₱0.00 revenue, after the sellers.
    sold_names = {(tp['product_name'] or '').strip().lower() for tp in top_products}
    for name in (Product.objects.filter(is_active=True)
                 .order_by('name').values_list('name', flat=True)):
        if (name or '').strip().lower() in sold_names:
            continue
        sold_names.add((name or '').strip().lower())
        top_products.append({
            'product_name': name, 'units': 0, 'revenue': Decimal('0'),
            'web_units': 0, 'walkin_units': 0,
            'web_revenue': Decimal('0'), 'walkin_revenue': Decimal('0'),
            'product_deleted': False, 'product_deleted_permanent': False,
            'category_deleted': False,
        })

    # ── Ownership: which products are ours vs. a partner's ──────────────
    _owner_by_name = {}
    for _n, _pn in (Product.all_objects.filter(partner__isnull=False)
                    .values_list('name', 'partner__name')):
        _owner_by_name[(_n or '').strip().lower()] = _pn
    for tp in top_products:
        tp['partner_name'] = _owner_by_name.get((tp['product_name'] or '').strip().lower(), '')

    _money = DecimalField(max_digits=14, decimal_places=2)
    _owner_sales = {
        (r['product__partner__name'] or ''): r
        for r in top_items_qs.values('product__partner__name').annotate(
            units=Sum('quantity'),
            revenue=Sum(ExpressionWrapper(F('product_price') * F('quantity'), output_field=_money)),
        )
    }
    sales_by_owner = [{
        'label': 'Likhalaya (ours)', 'is_partner': False, 'is_active': True,
        'units': _owner_sales.get('', {}).get('units') or 0,
        'revenue': _owner_sales.get('', {}).get('revenue') or Decimal('0'),
    }]
    for _p in Partner.objects.order_by('name'):
        _row = _owner_sales.get(_p.name, {})
        _units = _row.get('units') or 0
        if not _p.is_active and not _units:
            continue
        sales_by_owner.append({
            'label': _p.name, 'is_partner': True, 'is_active': _p.is_active,
            'units': _units, 'revenue': _row.get('revenue') or Decimal('0'),
        })

    # Trend chart is anchored to the selected YEAR (Jan–Dec) rather than a
    # rolling window that could bleed across years, so it never mixes data
    # outside the period the administrator has chosen.
    monthly_trend = (Order.objects.filter(created_at__year=selected_year)
                     .exclude(status='cancelled')
                     .annotate(month=TruncMonth('created_at'))
                     .values('month')
                     .annotate(orders=Count('id'), revenue=Sum('total'))
                     .order_by('month'))

    # ── Monthly History — full-year breakdown for the selected year ──
    period_rows = {p.month: p for p in MonthlyPeriod.objects.filter(year=selected_year)}
    monthly_history = []
    for m in range(1, 13):
        m_fin = _financial_summary(selected_year, m)
        m_pdl = _pdl_calculation(selected_year, m, m_fin['product_income'])
        m_period = period_rows.get(m)
        monthly_history.append({
            'month': m,
            'month_name': calendar.month_name[m],
            'product_income': m_fin['product_income'],
            'shipping_income': m_fin['shipping_income'],
            'gross_total': m_fin['gross_total'],
            'order_count': m_fin['order_count'],
            'gcash_income': next((r['product_income'] for r in m_fin['payment_breakdown'] if r['payment_method'] == 'gcash'), Decimal('0')),
            'cod_income': next((r['product_income'] for r in m_fin['payment_breakdown'] if r['payment_method'] == 'cod'), Decimal('0')),
            'walkin_income': next((r['product_income'] for r in m_fin['channel_breakdown'] if r['channel'] == 'walk_in'), Decimal('0')),
            'website_income': next((r['product_income'] for r in m_fin['channel_breakdown'] if r['channel'] == 'website'), Decimal('0')),
            'approved_expenses': m_pdl['approved_expenses'],
            'net_product_income': m_pdl['net_product_income'],
            'status': m_period.get_status_display() if m_period else 'Open',
            'is_finalized': m_period.is_finalized if m_period else False,
        })

    # Figures shown in the KPI cards / summary: one month, or the whole year.
    if view_mode == 'year':
        kpi = {
            'product_income': sum((r['product_income'] for r in monthly_history), Decimal('0')),
            'shipping_income': sum((r['shipping_income'] for r in monthly_history), Decimal('0')),
            'gross_total': sum((r['gross_total'] for r in monthly_history), Decimal('0')),
            'gcash_income': sum((r['gcash_income'] for r in monthly_history), Decimal('0')),
            'cod_income': sum((r['cod_income'] for r in monthly_history), Decimal('0')),
            'walkin_income': sum((r['walkin_income'] for r in monthly_history), Decimal('0')),
            'website_income': sum((r['website_income'] for r in monthly_history), Decimal('0')),
            'order_count': sum(r['order_count'] for r in monthly_history),
            'approved_expenses': sum((r['approved_expenses'] for r in monthly_history), Decimal('0')),
            'net_product_income': sum((r['net_product_income'] for r in monthly_history), Decimal('0')),
        }
    else:
        kpi = {
            'product_income': financials['product_income'],
            'shipping_income': financials['shipping_income'],
            'gross_total': financials['gross_total'],
            'gcash_income': gcash_product_income,
            'cod_income': cod_product_income,
            'walkin_income': next((r['product_income'] for r in financials['channel_breakdown'] if r['channel'] == 'walk_in'), Decimal('0')),
            'website_income': next((r['product_income'] for r in financials['channel_breakdown'] if r['channel'] == 'website'), Decimal('0')),
            'order_count': financials['order_count'],
            'approved_expenses': pdl['approved_expenses'],
            'net_product_income': pdl['net_product_income'],
        }

    # Weekly breakdown of the selected month (delivered orders, same revenue
    # date rule as the rest of the report). Weeks are days 1-7, 8-14, 15-21,
    # 22-28 and 29-end, so every week has a clear date range.
    weekly_rows = []
    if view_mode == 'month':
        days_in_month = calendar.monthrange(selected_year, selected_month)[1]
        month_abbr = calendar.month_abbr[selected_month]
        for i, start in enumerate(range(1, days_in_month + 1, 7), start=1):
            end = min(start + 6, days_in_month)
            weekly_rows.append({
                'week': i,
                'start': start,
                'end': end,
                'range_label': f'{month_abbr} {start}–{end}',
                'order_count': 0,
                'product_income': Decimal('0'),
                'shipping_income': Decimal('0'),
                'gross_total': Decimal('0'),
            })
        for o in financials['orders_qs'].values('revenue_date', 'subtotal', 'shipping_fee', 'total'):
            day = o['revenue_date'].astimezone(timezone.get_current_timezone()).day \
                if timezone.is_aware(o['revenue_date']) else o['revenue_date'].day
            row = weekly_rows[min((day - 1) // 7, len(weekly_rows) - 1)]
            row['order_count'] += 1
            row['product_income'] += o['subtotal'] or Decimal('0')
            row['shipping_income'] += o['shipping_fee'] or Decimal('0')
            row['gross_total'] += o['total'] or Decimal('0')

    # Orders placed this period that are still on their way (not yet delivered, not
    # cancelled). They are NOT in the "money received" cards until delivered.
    in_progress = [r for r in sales_by_status
                   if r['status'] in ('pending', 'processing', 'confirmed', 'shipped')]
    awaiting_count = sum(r['count'] for r in in_progress)
    awaiting_value = sum((r['revenue'] or 0) for r in in_progress)

    # Website vs Walk-in for the period shown (the month, or the whole year)
    channel_rows = (_channel_breakdown(_delivered_qs) if view_mode == 'year'
                    else financials['channel_breakdown'])
    channel_totals = {
        'orders': sum(r['orders'] for r in channel_rows),
        'product_income': sum((r['product_income'] for r in channel_rows), Decimal('0')),
        'shipping_income': sum((r['shipping_income'] for r in channel_rows), Decimal('0')),
        'total': sum((r['total'] for r in channel_rows), Decimal('0')),
    }

    ctx = {
        'channel_rows': channel_rows,
        'channel_totals': channel_totals,
        'available_years': available_years,
        'months': [(i, calendar.month_name[i]) for i in range(1, 13)],
        'selected_year': selected_year,
        'selected_month': selected_month,
        'period_label': period_label,
        'month_label': month_label,
        'view_mode': view_mode,
        'kpi': kpi,
        'weekly_rows': weekly_rows,
        'financials': financials,
        'gcash_product_income': gcash_product_income,
        'cod_product_income': cod_product_income,
        'pdl': pdl,
        'monthly_period': monthly_period,
        'expenses': expenses,
        'sales_by_status': sales_by_status,
        'sales_total_orders': sales_total_orders,
        'awaiting_count': awaiting_count,
        'awaiting_value': awaiting_value,
        'top_products': top_products,
        'sales_by_owner': sales_by_owner,
        'income_by_partner': income_by_partner,
        'income_by_partner_total': income_by_partner_total,
        'monthly_trend': monthly_trend,
        'monthly_history': monthly_history,
        'expense_categories': Expense.CATEGORY_CHOICES,
    }
    return render(request, 'dashboard/reports.html', ctx)


@staff_required
@require_POST
def reports_expense_add(request):
    year, month = _resolve_selected_period(request)
    period = MonthlyPeriod.get_or_create_for(year, month)
    redirect_url = _reports_redirect_url(year, month)

    if period.is_finalized:
        messages.error(request, f'{period.month_name} {period.year} is finalized. Reopen it before adding expenses.')
        return redirect(redirect_url)

    description = (request.POST.get('description') or '').strip()
    amount_raw = (request.POST.get('amount') or '').strip()
    category = request.POST.get('category') or 'other'

    if not description:
        messages.error(request, 'Enter a description for the expense.')
        return redirect(redirect_url)
    try:
        amount = Decimal(amount_raw)
        if amount <= 0:
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        messages.error(request, 'Enter a valid expense amount greater than zero.')
        return redirect(redirect_url)

    expense = Expense.objects.create(
        period=period, description=description, amount=amount,
        category=category, added_by=request.user,
    )
    log_activity(
        request, action='create',
        description=f'Added expense "{description}" (₱{amount:,.2f}) for {period.month_name} {period.year}',
        resource='Expense', resource_label=description[:255], new_value=f'₱{amount:,.2f}',
    )
    messages.success(request, 'Expense added. It needs admin approval before it affects Net Product Income.')
    return redirect(redirect_url)


@admin_required
@require_POST
def reports_expense_approve(request, pk):
    expense = get_object_or_404(Expense, pk=pk)
    year, month = expense.period.year, expense.period.month
    redirect_url = _reports_redirect_url(year, month)

    if expense.period.is_finalized:
        messages.error(request, 'This month is finalized. Reopen it before approving expenses.')
        return redirect(redirect_url)
    if expense.is_approved:
        messages.info(request, 'That expense is already approved.')
        return redirect(redirect_url)

    expense.is_approved = True
    expense.approved_by = request.user
    expense.approved_at = timezone.now()
    expense.save(update_fields=['is_approved', 'approved_by', 'approved_at'])
    log_activity(
        request, action='update',
        description=f'Approved expense "{expense.description}" (₱{expense.amount:,.2f})',
        resource='Expense', resource_label=expense.description[:255],
        previous_value='Pending', new_value='Approved',
    )
    messages.success(request, 'Expense approved.')
    return redirect(redirect_url)


@admin_required
@require_POST
def reports_expense_delete(request, pk):
    expense = get_object_or_404(Expense, pk=pk)
    year, month = expense.period.year, expense.period.month
    redirect_url = _reports_redirect_url(year, month)

    if expense.period.is_finalized:
        messages.error(request, 'This month is finalized. Reopen it before deleting expenses.')
        return redirect(redirect_url)

    label = expense.description
    amount = expense.amount
    expense.delete()
    log_activity(
        request, action='delete',
        description=f'Deleted expense "{label}" (₱{amount:,.2f})',
        resource='Expense', resource_label=label[:255], previous_value=f'₱{amount:,.2f}',
    )
    messages.success(request, 'Expense deleted.')
    return redirect(redirect_url)


@admin_required
@require_POST
def reports_finalize_month(request):
    year, month = _resolve_selected_period(request)
    redirect_url = _reports_redirect_url(year, month)
    period = MonthlyPeriod.get_or_create_for(year, month)

    if period.is_finalized:
        messages.info(request, f'{period.month_name} {period.year} is already finalized.')
        return redirect(redirect_url)

    financials = _financial_summary(year, month)
    pdl = _pdl_calculation(year, month, financials['product_income'])

    period.status = MonthlyPeriod.STATUS_FINALIZED
    period.finalized_by = request.user
    period.finalized_at = timezone.now()
    period.locked_product_income = financials['product_income']
    period.locked_shipping_income = financials['shipping_income']
    period.locked_approved_expenses = pdl['approved_expenses']
    period.locked_net_product_income = pdl['net_product_income']
    period.save()

    log_activity(
        request, action='update',
        description=(
            f'Finalized {period.month_name} {period.year}. '
            f'Net Product Income ₱{pdl["net_product_income"]:,.2f}.'
        ),
        resource='MonthlyPeriod', resource_label=f'{period.month_name} {period.year}',
        previous_value='Open', new_value='Finalized',
    )
    messages.success(request, f'{period.month_name} {period.year} has been finalized and locked.')
    return redirect(redirect_url)


@admin_required
@require_POST
def reports_reopen_month(request):
    year, month = _resolve_selected_period(request)
    redirect_url = _reports_redirect_url(year, month)
    period = get_object_or_404(MonthlyPeriod, year=year, month=month)

    if not period.is_finalized:
        messages.info(request, f'{period.month_name} {period.year} is already open.')
        return redirect(redirect_url)

    period.status = MonthlyPeriod.STATUS_OPEN
    period.reopened_by = request.user
    period.reopened_at = timezone.now()
    period.save()

    log_activity(
        request, action='update',
        description=f'Reopened {period.month_name} {period.year} for editing.',
        resource='MonthlyPeriod', resource_label=f'{period.month_name} {period.year}',
        previous_value='Finalized', new_value='Open',
    )
    messages.success(request, f'{period.month_name} {period.year} has been reopened. Its previously locked figures are kept until re-finalized.')
    return redirect(redirect_url)


@admin_required
@throttle(_export_throttle_key, EXPORT_MAX_PER_HOUR)
def reports_export_excel(request):
    """Branded, print-ready Excel export of the Financial Report — always
    for exactly one selected month/year, matching what's on screen."""
    now = timezone.now()
    selected_year, selected_month = _resolve_selected_period(request)
    period_label = date(selected_year, selected_month, 1).strftime('%B %Y')

    financials = _financial_summary(selected_year, selected_month)
    pdl = _pdl_calculation(selected_year, selected_month, financials['product_income'])
    orders_qs = financials['orders_qs'].order_by('delivery_confirmed_at', 'created_at')

    gcash_row = next((r for r in financials['payment_breakdown'] if r['payment_method'] == 'gcash'), None)
    cod_row = next((r for r in financials['payment_breakdown'] if r['payment_method'] == 'cod'), None)
    gcash_total = gcash_row['total'] if gcash_row else Decimal('0')
    cod_total = cod_row['total'] if cod_row else Decimal('0')
    gcash_product = gcash_row['product_income'] if gcash_row else Decimal('0')
    cod_product = cod_row['product_income'] if cod_row else Decimal('0')

    BLACK = '000000'
    DARK_GRAY = '333333'
    MID_GRAY = '666666'
    LIGHT_GRAY = 'F2F2F2'
    HEADER_GRAY = 'D9D9D9'
    WHITE = 'FFFFFF'

    title_font = Font(name='Calibri', size=18, bold=True, color=BLACK)
    subtitle_font = Font(name='Calibri', size=10, italic=True, color=MID_GRAY)
    section_font = Font(name='Calibri', size=12, bold=True, color=BLACK)
    header_font = Font(name='Calibri', size=10, bold=True, color=BLACK)
    label_font = Font(name='Calibri', size=10, color=MID_GRAY)
    value_font = Font(name='Calibri', size=14, bold=True, color=BLACK)
    body_font = Font(name='Calibri', size=10, color=DARK_GRAY)
    total_font = Font(name='Calibri', size=10, bold=True, color=BLACK)

    section_fill = PatternFill('solid', fgColor=HEADER_GRAY)
    header_fill = PatternFill('solid', fgColor=HEADER_GRAY)
    zebra_fill = PatternFill('solid', fgColor=LIGHT_GRAY)
    white_fill = PatternFill('solid', fgColor=WHITE)

    thin = Side(style='thin', color='CCCCCC')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal='center', vertical='center')
    left = Alignment(horizontal='left', vertical='center')

    wb = Workbook()

    # ── Sheet 1: Financial Summary ──
    ws = wb.active
    ws.title = 'Financial Summary'
    ws.sheet_view.showGridLines = False
    for i, w in enumerate([32, 20, 20, 20, 20], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w

    row = 1
    ws.merge_cells(f'A{row}:E{row}')
    c = ws[f'A{row}']; c.value = 'LIKHALAYA'; c.font = title_font; c.alignment = center
    row += 1
    ws.merge_cells(f'A{row}:E{row}')
    c = ws[f'A{row}']; c.value = 'PDL Market — Monthly Financial Report'
    c.font = Font(name='Calibri', size=11, bold=True, color=DARK_GRAY); c.alignment = center
    row += 1
    ws.merge_cells(f'A{row}:E{row}')
    c = ws[f'A{row}']; c.value = f'Period: {period_label}'
    c.font = Font(name='Calibri', size=10, bold=True, color=BLACK); c.alignment = center
    row += 1
    ws.merge_cells(f'A{row}:E{row}')
    c = ws[f'A{row}']; c.value = f'Generated {now.strftime("%B %d, %Y at %I:%M %p")}'
    c.font = subtitle_font; c.alignment = center
    row += 2

    def section_header(title):
        nonlocal row
        ws.merge_cells(f'A{row}:E{row}')
        cell = ws[f'A{row}']
        cell.value = title
        cell.font = section_font
        cell.alignment = center
        for col in ['A', 'B', 'C', 'D', 'E']:
            ws[f'{col}{row}'].fill = section_fill
        ws.row_dimensions[row].height = 20
        row += 1

    def label_value_row(label, value, bold=False):
        nonlocal row
        ws.merge_cells(f'A{row}:C{row}')
        lc = ws[f'A{row}']; lc.value = label; lc.font = total_font if bold else body_font
        lc.alignment = left; lc.border = border
        ws.merge_cells(f'D{row}:E{row}')
        vc = ws[f'D{row}']; vc.value = value; vc.font = total_font if bold else body_font
        vc.alignment = center; vc.border = border
        for col in ['A', 'B', 'C']:
            ws[f'{col}{row}'].border = border
        row += 1

    section_header('Monthly Financial Summary')
    label_value_row('Product Income', f"₱{financials['product_income']:,.2f}")
    label_value_row('Shipping Fee Income', f"₱{financials['shipping_income']:,.2f}")
    label_value_row('Total Order Value (Product + Shipping)', f"₱{financials['gross_total']:,.2f}", bold=True)
    row += 1
    label_value_row('GCash Income (Product + Shipping)', f"₱{gcash_total:,.2f}")
    label_value_row('Cash on Delivery Income (Product + Shipping)', f"₱{cod_total:,.2f}")
    row += 1
    label_value_row('Approved Expenses', f"₱{pdl['approved_expenses']:,.2f}")
    label_value_row('Net Product Income', f"₱{pdl['net_product_income']:,.2f}", bold=True)
    row += 1
    period_status = pdl['period'].get_status_display() if pdl['period'] else 'Open'
    label_value_row('Month Status', period_status)
    if pdl['is_locked']:
        row += 1
        ws.merge_cells(f'A{row}:E{row}')
        note = ws[f'A{row}']
        note.value = 'This month is finalized. Figures above are the locked snapshot recorded at finalization.'
        note.font = subtitle_font
        note.alignment = center
        row += 1
    row += 1
    ws.merge_cells(f'A{row}:E{row}')
    note = ws[f'A{row}']
    note.value = 'PDL sharing is decided and distributed by the coordinator outside this system.'
    note.font = subtitle_font
    note.alignment = center
    row += 2

    # Income by Payment Method
    section_header('Income by Payment Method')
    headers = ['Payment Method', 'Product Income', 'Shipping Fees', 'Total', 'Orders']
    for h, col in zip(headers, ['A', 'B', 'C', 'D', 'E']):
        cell = ws[f'{col}{row}']
        cell.value = h; cell.font = header_font; cell.fill = header_fill
        cell.alignment = center; cell.border = border
    row += 1
    payment_display = Order.PAYMENT_LABELS
    for i, r in enumerate(financials['payment_breakdown']):
        fill = zebra_fill if i % 2 else white_fill
        values = [
            payment_display.get(r['payment_method'], r['payment_method']),
            f"₱{r['product_income'] or 0:,.2f}",
            f"₱{r['shipping_income'] or 0:,.2f}",
            f"₱{r['total'] or 0:,.2f}",
            r['orders'],
        ]
        for v, col in zip(values, ['A', 'B', 'C', 'D', 'E']):
            cell = ws[f'{col}{row}']
            cell.value = v; cell.font = body_font; cell.fill = fill
            cell.alignment = center; cell.border = border
        row += 1
    totals = ['TOTAL', f"₱{financials['product_income']:,.2f}", f"₱{financials['shipping_income']:,.2f}",
              f"₱{financials['gross_total']:,.2f}", financials['order_count']]
    for v, col in zip(totals, ['A', 'B', 'C', 'D', 'E']):
        cell = ws[f'{col}{row}']
        cell.value = v; cell.font = total_font; cell.fill = header_fill
        cell.alignment = center; cell.border = border
    row += 2

    # Income by Sales Channel (Website vs Walk-in)
    section_header('Income by Sales Channel')
    headers = ['Channel', 'Product Income', 'Shipping Fees', 'Total', 'Orders']
    for h, col in zip(headers, ['A', 'B', 'C', 'D', 'E']):
        cell = ws[f'{col}{row}']
        cell.value = h; cell.font = header_font; cell.fill = header_fill
        cell.alignment = center; cell.border = border
    row += 1
    for i, r in enumerate(financials['channel_breakdown']):
        fill = zebra_fill if i % 2 else white_fill
        values = [r['label'], f"₱{r['product_income']:,.2f}", f"₱{r['shipping_income']:,.2f}",
                  f"₱{r['total']:,.2f}", r['orders']]
        for v, col in zip(values, ['A', 'B', 'C', 'D', 'E']):
            cell = ws[f'{col}{row}']
            cell.value = v; cell.font = body_font; cell.fill = fill
            cell.alignment = center; cell.border = border
        row += 1
    totals = ['TOTAL', f"₱{financials['product_income']:,.2f}", f"₱{financials['shipping_income']:,.2f}",
              f"₱{financials['gross_total']:,.2f}", financials['order_count']]
    for v, col in zip(totals, ['A', 'B', 'C', 'D', 'E']):
        cell = ws[f'{col}{row}']
        cell.value = v; cell.font = total_font; cell.fill = header_fill
        cell.alignment = center; cell.border = border
    row += 3

    ws.merge_cells(f'A{row}:E{row}')
    footer = ws[f'A{row}']
    footer.value = 'Likhalaya PDL Market — Confidential internal financial report'
    footer.font = Font(name='Calibri', size=8, italic=True, color='AAAAAA')
    footer.alignment = center

    ws.print_area = f'A1:E{row}'
    ws.page_setup.orientation = 'portrait'
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_options.horizontalCentered = True
    ws.page_margins.left = 0.4
    ws.page_margins.right = 0.4
    ws.page_margins.top = 0.5
    ws.page_margins.bottom = 0.5

    # ── Sheet 2: Orders ──
    ws2 = wb.create_sheet('Orders')
    ws2.sheet_view.showGridLines = False
    headers = ['Order ID', 'Delivery Date', 'Channel', 'Payment Method', 'Product Income', 'Shipping Fee', 'Order Total', 'Status']
    widths = [14, 18, 16, 16, 16, 14, 14, 14]
    for i, w in enumerate(widths, start=1):
        ws2.column_dimensions[get_column_letter(i)].width = w
    for col_idx, h in enumerate(headers, start=1):
        cell = ws2.cell(row=1, column=col_idx)
        cell.value = h; cell.font = header_font; cell.fill = header_fill
        cell.alignment = center; cell.border = border
    status_display = dict(Order.STATUS_CHOICES)
    r_idx = 2
    for i, o in enumerate(orders_qs):
        fill = zebra_fill if i % 2 else white_fill
        delivery_date = o.delivery_confirmed_at or o.created_at
        row_values = [
            o.order_number,
            delivery_date.strftime('%Y-%m-%d %I:%M %p') if delivery_date else '—',
            o.get_sales_channel_display(),
            payment_display.get(o.payment_method, o.payment_method),
            f"₱{o.subtotal:,.2f}",
            f"₱{o.shipping_fee:,.2f}",
            f"₱{o.total:,.2f}",
            status_display.get(o.status, o.status),
        ]
        for col_idx, v in enumerate(row_values, start=1):
            cell = ws2.cell(row=r_idx, column=col_idx)
            cell.value = v; cell.font = body_font; cell.fill = fill
            cell.alignment = center; cell.border = border
        r_idx += 1
    ws2.print_area = f'A1:H{max(r_idx - 1, 1)}'
    ws2.page_setup.orientation = 'landscape'
    ws2.page_setup.fitToWidth = 1
    ws2.sheet_properties.pageSetUpPr.fitToPage = True

    # ── Sheet 3: PDL Share ── (calculation only — no individual payout tracking)
    ws3 = wb.create_sheet('PDL Share')
    ws3.sheet_view.showGridLines = False
    for i, w in enumerate([28, 22], start=1):
        ws3.column_dimensions[get_column_letter(i)].width = w
    row = 1
    ws3.merge_cells(f'A{row}:B{row}')
    c = ws3[f'A{row}']; c.value = f'PDL Share Calculation — {period_label}'
    c.font = section_font; c.alignment = center; c.fill = section_fill
    row += 2
    pdl_rows = [
        ('Product Income', f"₱{financials['product_income']:,.2f}"),
        ('Approved Expenses', f"₱{pdl['approved_expenses']:,.2f}"),
        ('Net Product Income', f"₱{pdl['net_product_income']:,.2f}"),
        ('Month Status', period_status),
    ]
    for label, value in pdl_rows:
        ws3[f'A{row}'].value = label; ws3[f'A{row}'].font = body_font
        ws3[f'A{row}'].border = border; ws3[f'A{row}'].alignment = left
        ws3[f'B{row}'].value = value; ws3[f'B{row}'].font = total_font
        ws3[f'B{row}'].border = border; ws3[f'B{row}'].alignment = center
        row += 1
    row += 1
    ws3.merge_cells(f'A{row}:B{row}')
    note = ws3[f'A{row}']
    note.value = 'Actual PDL distribution is handled manually by the client and is outside this system.'
    note.font = subtitle_font
    note.alignment = center

    buffer_bytes = _xlsx_bytes(wb)
    response = HttpResponse(
        buffer_bytes,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    filename = f'Likhalaya_Financial_Report_{selected_year}_{selected_month:02d}.xlsx'
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


# ─── Customer Dashboard ─────────────────────────────────────────────────────────
@login_required
def customer_dashboard(request):
    orders = Order.objects.filter(user=request.user).prefetch_related('items').order_by('-created_at')
    stats = {
        'total_orders': orders.count(),
        'pending': orders.filter(status='pending').count(),
        'delivered': orders.filter(status='delivered').count(),
        'total_spent': orders.filter(status='delivered').aggregate(t=Sum('total'))['t'] or 0,
    }
    recent_orders = orders[:5]
    return render(request, 'dashboard/customer/home.html', {
        'stats': stats,
        'recent_orders': recent_orders,
    })


# ─── Livelihood Videos ──────────────────────────────────────────────────────────
@staff_required
def video_list(request):
    videos = LivelihoodVideo.objects.all().order_by('order', '-created_at')
    return render(request, 'dashboard/videos/list.html', {'videos': videos})


@staff_required
def video_create(request):
    from store.forms import LivelihoodVideoForm
    if request.method == 'POST':
        form = LivelihoodVideoForm(request.POST, request.FILES)
        if form.is_valid():
            video = form.save()
            log_activity(request, 'create', f'Added livelihood video "{video.title}"',
                         resource='LivelihoodVideo', resource_label=video.title)
            messages.success(request, 'Video added.')
            return redirect('dashboard:video_list')
        else:
            for error in form.errors.get('show_on_home', []):
                messages.error(request, error)
    else:
        form = LivelihoodVideoForm()
    home_count = LivelihoodVideo.objects.filter(show_on_home=True).count()
    return render(request, 'dashboard/videos/form.html', {
        'form': form, 'title': 'Add Video', 'home_count': home_count,
    })


@admin_required
def video_edit(request, pk):
    from store.forms import LivelihoodVideoForm
    video = get_object_or_404(LivelihoodVideo, pk=pk)
    if request.method == 'POST':
        form = LivelihoodVideoForm(request.POST, request.FILES, instance=video)
        if form.is_valid():
            form.save()
            log_activity(request, 'update', f'Updated livelihood video "{video.title}"',
                         resource='LivelihoodVideo', resource_label=video.title)
            messages.success(request, 'Video updated.')
            return redirect('dashboard:video_list')
        else:
            for error in form.errors.get('show_on_home', []):
                messages.error(request, error)
    else:
        form = LivelihoodVideoForm(instance=video)
    home_count = LivelihoodVideo.objects.filter(show_on_home=True).exclude(pk=video.pk).count()
    return render(request, 'dashboard/videos/form.html', {
        'form': form, 'title': 'Edit Video', 'video': video, 'home_count': home_count,
    })


@admin_required
def video_delete(request, pk):
    video = get_object_or_404(LivelihoodVideo, pk=pk)
    if request.method == 'POST':
        title = video.title
        video.archive(by_user=request.user)
        log_activity(request, 'delete', f'Archived livelihood video "{title}"',
                     resource='LivelihoodVideo', resource_label=title)
        messages.success(request, f'Video "{title}" moved to the Archive.')
        return redirect('dashboard:video_list')
    return render(request, 'dashboard/videos/confirm_delete.html', {'video': video})


@admin_required
def video_restore(request, pk):
    video = get_object_or_404(LivelihoodVideo.all_objects, pk=pk, is_deleted=True)
    if request.method == 'POST':
        video.restore()
        log_activity(request, 'restore', f'Restored livelihood video "{video.title}"',
                     resource='LivelihoodVideo', resource_label=video.title)
        messages.success(request, f'Video "{video.title}" restored.')
    return _archive_redirect('videos')


@admin_required
def video_delete_permanent(request, pk):
    video = get_object_or_404(LivelihoodVideo.all_objects, pk=pk, is_deleted=True)
    if request.method == 'POST':
        title = video.title
        log_activity(request, 'delete', f'Permanently deleted livelihood video "{title}"',
                     resource='LivelihoodVideo', resource_label=title)
        video.delete()
        messages.success(request, f'Video "{title}" permanently deleted.')
    return _archive_redirect('videos')

# ─── GCash QR Code Management ──────────────────────────────────────────────
QR_MIN_SIZE = 5 * 1024        # 5 KB
QR_MAX_SIZE = 2 * 1024 * 1024  # 2 MB
QR_ALLOWED_EXTS = ('.png', '.jpg', '.jpeg')


def _qr_validate_image(f):
    """Returns an error string, or None if the uploaded file is acceptable."""
    if not f:
        return 'Please choose a QR code image to upload.'
    name = f.name.lower()
    if not name.endswith(QR_ALLOWED_EXTS):
        return 'Only PNG, JPG, or JPEG image files are allowed.'
    if f.size < QR_MIN_SIZE:
        return 'That image is too small to be a real QR code. Please upload a genuine QR code image.'
    if f.size > QR_MAX_SIZE:
        return 'That image is too large (must be under 2 MB).'
    # Real-content check + re-encode (QR stays scannable: PNG is lossless,
    # JPEG is saved at high quality).
    return sanitize_image(f, max_bytes=QR_MAX_SIZE, quality=95)


@staff_required
def gcash_qr_manage(request):
    """Main Staff page: read-only view of the GCash QR code exactly as
    customers see it at checkout ("Pay with GCash"). Staff can look, but
    only an Administrator can upload, replace, or remove it — that's done
    from the separate Admin QR page (gcash_qr_admin)."""
    pending = GCashQRCode.get_pending_confirm()
    active = GCashQRCode.get_active()
    latest_request = None
    if active:
        latest_request = active.removal_requests.order_by('-created_at').first()

    return render(request, 'dashboard/gcash_qr/manage.html', {
        'pending': pending,
        'active': active,
        'latest_request': latest_request,
        'can_upload': GCashQRCode.can_staff_upload_new(),
        'removal_reasons': GCashQRRemovalRequest.REASON_CHOICES,
    })


@admin_required
@require_POST
def gcash_qr_upload(request):
    """Admin-only: selects a QR image. This does NOT activate it yet — it's
    saved as a pending preview that must be explicitly confirmed."""
    if not GCashQRCode.can_staff_upload_new():
        messages.error(request, 'A GCash QR code is already active or awaiting action. It must be cleared before uploading a new one.')
        return redirect('dashboard:gcash_qr_manage')

    f = request.FILES.get('image')
    error = _qr_validate_image(f)
    if error:
        messages.error(request, error)
        return redirect('dashboard:gcash_qr_manage')

    qr = GCashQRCode.objects.create(
        image=f, status=GCashQRCode.STATUS_PENDING_CONFIRM, uploaded_by=request.user,
    )
    log_activity(request, 'create', 'Uploaded a GCash QR code for preview (not yet activated)',
                 resource='GCashQRCode', resource_label=f'QR #{qr.pk}')
    messages.success(request, 'QR code uploaded. Review the preview carefully before confirming.')
    return redirect('dashboard:gcash_qr_manage')


@admin_required
@require_POST
def gcash_qr_cancel_preview(request, pk):
    """Discard an unconfirmed preview and return to the upload screen."""
    qr = get_object_or_404(GCashQRCode, pk=pk, status=GCashQRCode.STATUS_PENDING_CONFIRM)
    qr.delete()
    messages.info(request, 'Upload cancelled.')
    return redirect('dashboard:gcash_qr_manage')


@admin_required
@require_POST
def gcash_qr_confirm(request, pk):
    """Locks in the previewed QR code as the active GCash QR code. Only an
    Administrator can do this — once locked it can only be changed by an
    Administrator again."""
    qr = get_object_or_404(GCashQRCode, pk=pk, status=GCashQRCode.STATUS_PENDING_CONFIRM)
    qr.status = GCashQRCode.STATUS_ACTIVE_LOCKED
    qr.confirmed_at = timezone.now()
    qr.save(update_fields=['status', 'confirmed_at'])
    log_activity(request, 'status_change', 'Confirmed and activated a GCash QR code (now locked)',
                 resource='GCashQRCode', resource_label=f'QR #{qr.pk}',
                 previous_value='Pending Staff Confirmation', new_value='Active & Locked')
    messages.success(request, 'GCash QR code is now Active & Locked.')
    return redirect('dashboard:gcash_qr_manage')


@staff_required
def gcash_qr_request_removal(request, pk):
    """Staff-facing form to request that an Admin remove/replace the
    currently locked QR code."""
    qr = get_object_or_404(GCashQRCode, pk=pk)
    if qr.status not in (GCashQRCode.STATUS_ACTIVE_LOCKED,):
        messages.error(request, 'A removal request can only be submitted for an active, locked QR code.')
        return redirect('dashboard:gcash_qr_manage')

    if request.method == 'POST':
        reason = request.POST.get('reason', GCashQRRemovalRequest.REASON_OTHER)
        explanation = request.POST.get('explanation', '').strip()
        valid_reasons = dict(GCashQRRemovalRequest.REASON_CHOICES)
        if reason not in valid_reasons:
            reason = GCashQRRemovalRequest.REASON_OTHER
        if reason == GCashQRRemovalRequest.REASON_OTHER and not explanation:
            messages.error(request, 'Please provide an explanation for "Other reason".')
            return redirect('dashboard:gcash_qr_request_removal', pk=qr.pk)

        req = GCashQRRemovalRequest.objects.create(
            qr_code=qr, requested_by=request.user, reason=reason, explanation=explanation,
        )
        qr.status = GCashQRCode.STATUS_REMOVAL_PENDING
        qr.save(update_fields=['status'])
        log_activity(request, 'other', f'Requested removal of GCash QR code ({req.get_reason_display()})',
                     resource='GCashQRCode', resource_label=f'QR #{qr.pk}',
                     previous_value='Active & Locked', new_value='Removal Request Pending')
        messages.success(request, 'Your removal request has been submitted to the Administrator.')
        return redirect('dashboard:gcash_qr_manage')

    return render(request, 'dashboard/gcash_qr/request_removal.html', {
        'qr': qr,
        'removal_reasons': GCashQRRemovalRequest.REASON_CHOICES,
    })


# ── Admin authority ──
@admin_required
def gcash_qr_admin(request):
    """Admin overview: current QR code, its full history (paginated, 5 per
    page), and any pending or past Staff removal/replacement requests."""
    active = GCashQRCode.get_active()
    pending = GCashQRCode.get_pending_confirm()

    history_qs = GCashQRCode.objects.all().order_by('-created_at')
    paginator = Paginator(history_qs, 5)
    page_number = request.GET.get('history_page')
    history = paginator.get_page(page_number)

    requests_qs = GCashQRRemovalRequest.objects.select_related('qr_code', 'requested_by', 'decided_by').order_by('-created_at')[:25]

    return render(request, 'dashboard/gcash_qr/admin.html', {
        'active': active,
        'pending': pending,
        'history': history,
        'requests': requests_qs,
    })


@admin_required
@require_POST
def gcash_qr_request_approve(request, pk):
    """Admin approves a Staff removal request: the old QR is deactivated
    and Staff regain the ability to upload a replacement."""
    req = get_object_or_404(GCashQRRemovalRequest, pk=pk, status=GCashQRRemovalRequest.STATUS_PENDING)
    qr = req.qr_code
    decision_reason = request.POST.get('decision_reason', '').strip()

    req.status = GCashQRRemovalRequest.STATUS_APPROVED
    req.decided_by = request.user
    req.decision_reason = decision_reason
    req.decided_at = timezone.now()
    req.save(update_fields=['status', 'decided_by', 'decision_reason', 'decided_at'])

    qr.status = GCashQRCode.STATUS_INACTIVE
    qr.deactivated_at = timezone.now()
    qr.save(update_fields=['status', 'deactivated_at'])

    log_activity(request, 'status_change', 'Approved GCash QR removal request — QR deactivated, Staff can upload a replacement',
                 resource='GCashQRCode', resource_label=f'QR #{qr.pk}',
                 previous_value='Removal Request Pending', new_value='Removal Approved / Inactive')
    messages.success(request, 'Removal request approved. The QR code has been deactivated; Staff may now upload a new one.')
    return redirect('dashboard:gcash_qr_admin')


@admin_required
@require_POST
def gcash_qr_request_reject(request, pk):
    """Admin rejects a Staff removal request: the existing QR stays active
    and locked."""
    req = get_object_or_404(GCashQRRemovalRequest, pk=pk, status=GCashQRRemovalRequest.STATUS_PENDING)
    qr = req.qr_code
    decision_reason = request.POST.get('decision_reason', '').strip()

    req.status = GCashQRRemovalRequest.STATUS_REJECTED
    req.decided_by = request.user
    req.decision_reason = decision_reason
    req.decided_at = timezone.now()
    req.save(update_fields=['status', 'decided_by', 'decision_reason', 'decided_at'])

    qr.status = GCashQRCode.STATUS_REMOVAL_REJECTED
    qr.save(update_fields=['status'])

    log_activity(request, 'status_change', 'Rejected GCash QR removal request — QR remains active and locked',
                 resource='GCashQRCode', resource_label=f'QR #{qr.pk}',
                 previous_value='Removal Request Pending', new_value='Removal Rejected')
    messages.success(request, 'Removal request rejected. The current QR code remains active and locked.')
    return redirect('dashboard:gcash_qr_admin')


@admin_required
@require_POST
def gcash_qr_admin_upload(request):
    """Admin override: directly upload the first/replacement QR code when
    there's no active one yet (no Staff confirmation step needed)."""
    f = request.FILES.get('image')
    error = _qr_validate_image(f)
    if error:
        messages.error(request, error)
        return redirect('dashboard:gcash_qr_admin')

    new_qr = GCashQRCode.objects.create(
        image=f, status=GCashQRCode.STATUS_ACTIVE_LOCKED, uploaded_by=request.user,
        confirmed_at=timezone.now(),
        account_name=request.POST.get('account_name', '').strip(),
        account_number=request.POST.get('account_number', '').strip(),
    )
    log_activity(request, 'create', 'Uploaded GCash QR code directly (Admin)',
                 resource='GCashQRCode', resource_label=f'QR #{new_qr.pk}')
    messages.success(request, 'GCash QR code uploaded and is now active.')
    return redirect('dashboard:gcash_qr_admin')


@admin_required
@require_POST
def gcash_qr_admin_update_details(request, pk):
    """Admin-only: update the account name/number shown alongside the
    currently active QR code, without touching the QR image itself."""
    qr = get_object_or_404(GCashQRCode, pk=pk)
    qr.account_name = request.POST.get('account_name', '').strip()
    qr.account_number = request.POST.get('account_number', '').strip()
    qr.save(update_fields=['account_name', 'account_number'])
    log_activity(request, 'update', 'Updated GCash account name/number shown at checkout',
                 resource='GCashQRCode', resource_label=f'QR #{qr.pk}')
    messages.success(request, 'Account details updated.')
    return redirect('dashboard:gcash_qr_admin')


@admin_required
@require_POST
def gcash_qr_admin_replace(request, pk):
    """Admin override: directly replace the active QR code, bypassing the
    Staff confirm/removal-request workflow entirely."""
    qr = get_object_or_404(GCashQRCode, pk=pk)
    f = request.FILES.get('image')
    error = _qr_validate_image(f)
    if error:
        messages.error(request, error)
        return redirect('dashboard:gcash_qr_admin')

    qr.status = GCashQRCode.STATUS_INACTIVE
    qr.deactivated_at = timezone.now()
    qr.save(update_fields=['status', 'deactivated_at'])

    new_qr = GCashQRCode.objects.create(
        image=f, status=GCashQRCode.STATUS_ACTIVE_LOCKED, uploaded_by=request.user,
        confirmed_at=timezone.now(),
        account_name=request.POST.get('account_name', '').strip(),
        account_number=request.POST.get('account_number', '').strip(),
    )
    log_activity(request, 'update', f'Replaced GCash QR code directly (Admin override), old QR #{qr.pk} deactivated',
                 resource='GCashQRCode', resource_label=f'QR #{new_qr.pk}')
    messages.success(request, 'GCash QR code replaced.')
    return redirect('dashboard:gcash_qr_admin')


@admin_required
@require_POST
def gcash_qr_admin_remove(request, pk):
    """Admin override: deactivate the active QR code directly, with no
    replacement uploaded yet. Staff can then upload a new one."""
    qr = get_object_or_404(GCashQRCode, pk=pk)
    qr.status = GCashQRCode.STATUS_INACTIVE
    qr.deactivated_at = timezone.now()
    qr.save(update_fields=['status', 'deactivated_at'])
    log_activity(request, 'delete', 'Removed active GCash QR code directly (Admin override)',
                 resource='GCashQRCode', resource_label=f'QR #{qr.pk}',
                 previous_value='Active & Locked', new_value='Inactive')
    messages.success(request, 'GCash QR code removed. Staff may now upload a new one.')
    return redirect('dashboard:gcash_qr_admin')