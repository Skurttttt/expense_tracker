from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib.auth import login
from django.contrib import messages
from django.http import HttpResponse
from django.db.models import Sum, Count
from django.utils import timezone
from django import forms
import datetime, csv, io
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from .models import Expense, Category, Budget
from .forms import RegisterForm, ExpenseForm, CategoryForm, BudgetForm


def register(request):
    if request.user.is_authenticated:
        return redirect('dashboard')
    if request.method == 'POST':
        form = RegisterForm(request.POST)
        if form.is_valid():
            user = form.save()
            # Seed default categories
            defaults = ['Food', 'Drinks', 'Transport', 'Bills', 'Groceries', 'Entertainment', 'Others']
            for name in defaults:
                Category.objects.create(user=user, name=name)
            login(request, user)
            return redirect('dashboard')
    else:
        form = RegisterForm()
    return render(request, 'expenses/register.html', {'form': form})


@login_required
def dashboard(request):
    user = request.user
    today = timezone.localdate()
    start_week = today - datetime.timedelta(days=today.weekday())
    start_month = today.replace(day=1)
    start_year = today.replace(month=1, day=1)

    filt = request.GET.get('filter', 'today')
    if filt == 'yesterday':
        qs = Expense.objects.filter(user=user, date=today - datetime.timedelta(days=1))
    elif filt == 'week':
        qs = Expense.objects.filter(user=user, date__gte=start_week, date__lte=today)
    elif filt == 'month':
        qs = Expense.objects.filter(user=user, date__gte=start_month, date__lte=today)
    elif filt == 'year':
        qs = Expense.objects.filter(user=user, date__gte=start_year, date__lte=today)
    else:
        qs = Expense.objects.filter(user=user, date=today)

    total = qs.aggregate(total=Sum('amount'))['total'] or 0
    per_cat = qs.values('category__name').annotate(total=Sum('amount'), count=Count('id')).order_by('-total')

    # Data for Chart.js
    chart_labels = [x['category__name'] or 'Uncategorized' for x in per_cat]
    chart_values = [float(x['total'] or 0) for x in per_cat]

    # Budgets (monthly) + simple progress
    monthly_budgets = Budget.objects.filter(user=user, period='monthly').select_related('category')
    spent_by_cat = dict(
        Expense.objects.filter(user=user, date__gte=start_month, date__lte=today)
        .values_list('category__id')
        .annotate(total=Sum('amount'))
    )
    budget_progress = []
    for b in monthly_budgets:
        spent = float(spent_by_cat.get(b.category_id, 0) or 0)
        budget_progress.append({
            'category': b.category.name,
            'limit': float(b.amount),
            'spent': spent,
            'remaining': float(b.amount) - spent
        })

    ctx = {
        'filter': filt,
        'expenses': qs[:50],
        'total': total,
        'per_cat': per_cat,
        'chart_labels': chart_labels,
        'chart_values': chart_values,
        'budget_progress': budget_progress
    }
    return render(request, 'expenses/dashboard.html', ctx)


@login_required
def expense_list(request):
    qs = Expense.objects.filter(user=request.user)
    return render(request, 'expenses/expense_list.html', {'expenses': qs})


@login_required
def expense_create(request):
    if request.method == 'POST':
        form = ExpenseForm(request.POST)
        form.instance.user = request.user
        if form.is_valid():
            # Require a budget for this category first
            cat = form.cleaned_data.get('category')
            if cat and not Budget.objects.filter(user=request.user, category=cat).exists():
                messages.warning(request, "Please set a budget for this category before adding an expense.")
                return redirect('budget_list')
            form.save()
            messages.success(request, "Expense saved.")
            return redirect('expense_list')
    else:
        form = ExpenseForm()
        form.fields['category'].queryset = Category.objects.filter(user=request.user)
    return render(request, 'expenses/expense_form.html', {'form': form, 'title': 'Add Expense'})


@login_required
def expense_update(request, pk):
    obj = get_object_or_404(Expense, pk=pk, user=request.user)
    if request.method == 'POST':
        form = ExpenseForm(request.POST, instance=obj)
        form.fields['category'].queryset = Category.objects.filter(user=request.user)
        if form.is_valid():
            # Enforce on edit too
            cat = form.cleaned_data.get('category')
            if cat and not Budget.objects.filter(user=request.user, category=cat).exists():
                messages.warning(request, "Please set a budget for this category before saving this expense.")
                return redirect('budget_list')
            form.save()
            messages.success(request, "Expense updated.")
            return redirect('expense_list')
    else:
        form = ExpenseForm(instance=obj)
        form.fields['category'].queryset = Category.objects.filter(user=request.user)
    return render(request, 'expenses/expense_form.html', {'form': form, 'title': 'Edit Expense'})


@login_required
def expense_delete(request, pk):
    obj = get_object_or_404(Expense, pk=pk, user=request.user)
    if request.method == 'POST':
        obj.delete()
        messages.success(request, "Expense deleted.")
        return redirect('expense_list')
    return render(request, 'expenses/expense_confirm_delete.html', {'expense': obj})


@login_required
def category_list(request):
    qs = Category.objects.filter(user=request.user)
    if request.method == 'POST':
        form = CategoryForm(request.POST)
        if form.is_valid():
            c = form.save(commit=False)
            c.user = request.user
            c.save()
            messages.success(request, "Category added.")
            return redirect('category_list')
    else:
        form = CategoryForm()
    return render(request, 'expenses/category_list.html', {'categories': qs, 'form': form})


@login_required
def category_add(request):
    return redirect('category_list')


# ---------- Budgets (accumulating) ----------
class BudgetIncrementForm(forms.Form):
    amount = forms.DecimalField(min_value=0, decimal_places=2, max_digits=12, label="Add amount")


@login_required
def budget_list(request):
    qs = Budget.objects.filter(user=request.user).select_related('category')
    if request.method == 'POST':
        form = BudgetForm(request.POST)
        form.fields['category'].queryset = Category.objects.filter(user=request.user)
        if form.is_valid():
            data = form.cleaned_data
            # If same (user, category, period) exists -> INCREMENT amount; else create it
            b, created = Budget.objects.get_or_create(
                user=request.user,
                category=data['category'],
                period=data['period'],
                defaults={'amount': data['amount']},
            )
            if created:
                messages.success(request, "Budget created.")
            else:
                b.amount = (b.amount or 0) + data['amount']
                b.save(update_fields=['amount'])
                messages.success(request, "Budget updated (increased).")
            return redirect('budget_list')
    else:
        form = BudgetForm()
        form.fields['category'].queryset = Category.objects.filter(user=request.user)
    return render(request, 'expenses/budget_list.html', {'budgets': qs, 'form': form})


@login_required
def budget_update(request, pk):
    """Update (increase) a specific budget via a small form."""
    budget = get_object_or_404(Budget, pk=pk, user=request.user)
    if request.method == 'POST':
        form = BudgetIncrementForm(request.POST)
        if form.is_valid():
            add_amt = form.cleaned_data['amount']
            budget.amount = (budget.amount or 0) + add_amt
            budget.save(update_fields=['amount'])
            messages.success(request, f"Budget for '{budget.category.name}' increased by {add_amt}.")
            return redirect('budget_list')
    else:
        form = BudgetIncrementForm()
    return render(request, 'expenses/budget_increment.html', {'budget': budget, 'form': form})


@login_required
def budget_add(request):
    return redirect('budget_list')


@login_required
def export_csv(request):
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename=expenses.csv'
    writer = csv.writer(response)
    writer.writerow(['date', 'category', 'amount', 'notes'])
    for e in Expense.objects.filter(user=request.user).select_related('category'):
        writer.writerow([e.date, e.category.name if e.category else '', e.amount, e.notes])
    return response


@login_required
def import_csv(request):
    if request.method == 'POST' and request.FILES.get('file'):
        f = request.FILES['file']
        data = io.TextIOWrapper(f.file, encoding='utf-8')
        reader = csv.DictReader(data)
        # Map of category name -> Category object (per-user)
        cat_map = {c.name.lower(): c for c in Category.objects.filter(user=request.user)}
        for row in reader:
            cat_name = (row.get('category') or '').strip()
            cat_obj = None
            if cat_name:
                cat_obj = cat_map.get(cat_name.lower())
                if not cat_obj:
                    cat_obj = Category.objects.create(user=request.user, name=cat_name)
                    cat_map[cat_name.lower()] = cat_obj
            Expense.objects.create(
                user=request.user,
                category=cat_obj,
                amount=row.get('amount') or 0,
                date=row.get('date') or timezone.localdate(),
                notes=row.get('notes') or ''
            )
        messages.success(request, "CSV imported.")
        return redirect('expense_list')
    return render(request, 'expenses/import_csv.html')


@login_required
def export_pdf(request):
    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename=expenses_report.pdf'
    p = canvas.Canvas(response, pagesize=letter)
    width, height = letter

    y = height - 50
    p.setFont('Helvetica-Bold', 16)
    p.drawString(50, y, 'Expense Report')
    y -= 20
    p.setFont('Helvetica', 10)
    p.drawString(50, y, f'User: {request.user.username}')
    y -= 20

    expenses = Expense.objects.filter(user=request.user).select_related('category')[:500]
    total = sum([float(e.amount) for e in expenses])
    p.drawString(50, y, f'Total: PHP {total:.2f}')
    y -= 20

    p.setFont('Helvetica-Bold', 10)
    p.drawString(50, y, 'Date')
    p.drawString(130, y, 'Category')
    p.drawString(300, y, 'Amount')
    p.drawString(380, y, 'Notes')
    y -= 15
    p.setFont('Helvetica', 9)

    for e in expenses:
        if y < 50:
            p.showPage()
            y = height - 50
        p.drawString(50, y, str(e.date))
        p.drawString(130, y, (e.category.name if e.category else ''))
        p.drawRightString(350, y, f"{float(e.amount):.2f}")
        p.drawString(380, y, (e.notes or '')[:60])
        y -= 12

    p.showPage()
    p.save()
    return response
