import datetime

from django import forms
from django.contrib.auth.models import User
from django.db import models

from commons.mixins import InitialMixin, FormControlMixin, SearchByNameMixin
from commons.functional import get_reviewer_label, validate_modelform_field, should_be_approved
from commons.forms import ApprovedOnlySearchForm, CustomLabeledModelChoiceField, user_model_choice_field

from funds.models import Approvement, Contributor
from funds.forms import CreateContributionForm
from tasks.models import Expense, Task

from .functional import get_budget_available_income, lock_budget
from .messages import Warnings
from .models import Budget, Income, Contribution
from .querysets import get_avaliable_for_select_contributions_queryset
from .signals import exprense_created, budget_item_reviewer_assigned
from histories.signals import audit_event_created

class CreateBudgetForm(
        forms.ModelForm, InitialMixin, FormControlMixin):
    __initial__ = ['fund', 'author']
    field_order = ['name', 'manager']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        InitialMixin.__init__(self)

        self.form.fund.widget = forms.HiddenInput()
        self.form.manager = user_model_choice_field(
            fund=self.fund, label='Manager')

        FormControlMixin.__init__(self, *args, **kwargs)

    def clean(self):
        validate_modelform_field('fund', self.initial, self.cleaned_data)
        return self.cleaned_data

    def save(self):
        self.instance.author = self.author
        return super().save()

    class Meta:
        model = Budget
        exclude = ['id', 'date_creted', 'closed_date',
                   'author', 'is_closed', 'payout_excess_contribution',
                   'approvement', 'approvements', 'reviewers']


class UpdateBudgetForm(CreateBudgetForm):
    def clean(self):
        if self.instance.is_closed:
            raise forms.ValidationError(
                Warnings.BUDGET_CANNOT_BE_CHANGED_IT_HAS_BEEN_CLOSED)

        if should_be_approved(self.instance):
            raise forms.ValidationError(
                Warnings.BUDGET_CANNOT_BE_CHANGED_IT_HAS_BEEN_APPROVED)

        validate_modelform_field('fund', self.initial, self.cleaned_data)
        return self.cleaned_data

    def clean_manager(self):
        manager = self.cleaned_data['manager']
        if manager is None and self.instance.manager:
            raise forms.ValidationError(
                Warnings.BUDGET_MANAGER_CANNOT_BE_UNDEFINED)
        return manager


class SearchBudgetForm(ApprovedOnlySearchForm, SearchByNameMixin):
    def __init__(self, fund, *args, **kwargs):
        super().__init__(*args, **kwargs)
        SearchByNameMixin.__init__(self)

        self.fields['manager'] = CustomLabeledModelChoiceField(
            label='Manager',
            queryset=User.objects.select_related(
            'volunteer_profile').filter(
            models.Q(volunteer_profile__fund=fund)
            & models.Exists(Budget.objects.filter(fund=fund, manager=models.OuterRef('pk')))),
            label_func=get_reviewer_label,
            required=False
        )
        
        FormControlMixin.__init__(self)

        self.fields['manager'].widget.attrs.update({
            'onchange': 'javascript:this.form.submit()'
        })
        self.order_fields(['approved_only', 'name'])
        self.__resolvers__['manager'] = lambda field: models.Q(manager=field)


class CreatePayoutExcessContributionForm(CreateContributionForm):
    __initial__ = ['fund', 'author', 'budget']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.form.amount.disabled = True
        self.fields.pop('contribution_date')
        self.form.contributor.queryset = Contributor.objects \
            .filter(fund=self.fund, is_internal=True)

    def clean(self):
        cleaned_data = super().clean()

        # read under the lock, so two requests cannot both pay out
        self.budget = lock_budget(self.budget)
        if not should_be_approved(self.budget):
            raise forms.ValidationError(Warnings.PAYOUT_BUDGET_IS_NOT_APPROVED)

        if self.budget.payout_excess_contribution_id:
            raise forms.ValidationError(Warnings.PAYOUT_ALREADY_MADE)

        amount = self.budget.avaliable_income_amount
        if amount <= 0:
            raise forms.ValidationError(Warnings.PAYOUT_NO_EXCESS)

        cleaned_data['amount'] = amount
        return cleaned_data

    def save(self):
        self.instance.contribution_date = datetime.datetime.utcnow()
        contribution = super().save()

        self.budget.payout_excess_contribution = contribution
        self.budget.save()

        return self.budget


class CreateIncomeForm(
        forms.ModelForm, InitialMixin, FormControlMixin):
    __initial__ = ['budget', 'author']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        InitialMixin.__init__(self)

        self.form.contribution = CustomLabeledModelChoiceField(lambda value: '%s - %s (%s)' % (
            value.contribution_date.strftime('%b. %d, %Y'),
            value.contributor.name, "{:2,}".format(value.amount - value.reserved_amount)),
            model=Contribution,
            queryset=get_avaliable_for_select_contributions_queryset(self.budget.fund), label='Contribution')

        self.form.budget.widget = forms.HiddenInput()
        self.form.budget.disabled = True
        self.form.reviewer = user_model_choice_field(
            queryset=self.budget.reviewers, label='Reviewer')

        FormControlMixin.__init__(self)

    def save(self):
        self.instance.author = self.author
        return super().save()

    def clean(self):
        budget = lock_budget(self.budget)
        if should_be_approved(budget):
            raise forms.ValidationError(
                Warnings.INCOME_CANNOT_BE_ADDED_BUDGET_HAS_BEEN_APPROVED)

        contribution = self.cleaned_data.get('contribution')
        amount = self.cleaned_data.get('amount')
        if contribution is None or amount is None:
            return self.cleaned_data

        # one contribution can fund several budgets, so it needs its own lock
        contribution = Contribution.objects.select_for_update().get(pk=contribution.pk)
        reserved_amount = contribution.incomes.aggregate(
            total=models.Sum('amount', default=0))['total']

        if (contribution.amount - reserved_amount) < amount:
            raise forms.ValidationError(Warnings.NO_CONTIBUTION)
        elif amount <= 0:
            raise forms.ValidationError(Warnings.INCOME_SHOULD_BE_POSITIVE)

        return self.cleaned_data

    class Meta:
        model = Income
        exclude = ['id', 'author',
                   'date_created', 'approvements',
                   'approvement']


class CreateExpenseForm(
        forms.ModelForm, InitialMixin, FormControlMixin):
    __initial__ = ['budget', 'project', 'author', 'task']

    field_order = ['task', 'amount', 'reviewer', 'notes']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        InitialMixin.__init__(self)

        self.form.budget.widget = forms.HiddenInput()
        self.form.project.widget = forms.HiddenInput()
        self.form.budget.disabled = True
        self.form.project.disabled = True
        self.form.amount.initial = self.task.estimated_expense_amount
        self.form.amount.disabled = True
        self.form.reviewer = user_model_choice_field(
            queryset=self.budget.reviewers, label='Reviewer')

        FormControlMixin.__init__(self)

    task = forms.ModelChoiceField(Task.objects, disabled=True, label='Task')

    def save(self):
        self.instance.author = self.author
        self.instance.save()
        
        self.task.expense = self.instance
        self.task.save()

        exprense_created.send(sender=Expense, instance=self.instance)

        return self.instance

    def clean(self):
        budget = lock_budget(self.budget)
        if should_be_approved(budget):
            raise forms.ValidationError(
                Warnings.EXPENSE_CANNOT_BE_ADDED_BUDGET_HAS_BEEN_APPROVED)

        # the view checked this before the lock was taken
        if Task.objects.filter(pk=self.task.pk, expense__isnull=False).exists():
            raise forms.ValidationError(Warnings.TASK_ALREADY_HAS_EXPENSE)

        avaliable_income_amount = get_budget_available_income(budget)

        if self.task.estimated_expense_amount > avaliable_income_amount:
            raise forms.ValidationError(
                f'Budget avaliabe amount is {avaliable_income_amount:,.2f}. \
                Can not create expense with amount {self.task.estimated_expense_amount:,.2f}')

        elif self.task.estimated_expense_amount <= 0:
            raise forms.ValidationError(Warnings.EXPENSE_SHOULD_BE_POSITIVE)

        return self.cleaned_data

    class Meta:
        model = Expense
        exclude = ['id', 'author',
                   'date_created', 'approvements',
                   'approvement']


class BaseApproveForm(
        forms.Form, InitialMixin, FormControlMixin):
    __initial__ = ['author', 'fund', 'target', 'url']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        InitialMixin.__init__(self)
        FormControlMixin.__init__(self)

    is_rejected = forms.BooleanField(label='Reject', required=False)
    notes = forms.CharField(widget=forms.Textarea(),
                            label='Notes', required=False)

    def clean(self):
        target = self.target
        lock_budget(target if isinstance(target, Budget) else target.budget)
        target.refresh_from_db()
        if should_be_approved(target):
            '''TODO: make more complex validation 
            - if budget amount already used in planing, etc'''
            raise forms.ValidationError(
                Warnings.BUDGET_ITEM_HAS_BEEN_ALREADY_APPROVED)

        return self.cleaned_data
    
    
    def save(self):
        approvement = Approvement.objects.create(
            author=self.author, fund=self.fund,
            notes=self.cleaned_data['notes'],
            is_rejected=self.cleaned_data['is_rejected'])

        self.target.approvement = approvement
        self.target.save()
        self.target.approvements.add(approvement)
        audit_event_created.send(
            sender=Budget,
            instance=self.target, 
            author=self.author,
            url=self.url, 
            name=f'Approve {self.target.__class__.__name__}', 
            details= {
                'is_rejected': approvement.is_rejected,
                'notes': approvement.notes
            }
        )
        return self.target


class BudgetItemApproveForm(BaseApproveForm):
    def clean(self):
        """Validate user access"""
        super().clean()

        if not self.target.reviewer_id:
            raise forms.ValidationError(Warnings.BUDGET_REVIEWER_NOT_ASSIGNED)

        if self.target.reviewer == self.author and \
                not self.target.budget.reviewers.filter(id=self.author.id).exists():
            raise forms.ValidationError(
                Warnings.CURRENT_USER_IS_NOT_BUDGET_ITEM_REVIEWER)

        if should_be_approved(self.target.budget):
            raise forms.ValidationError(
                Warnings.BUDGET_CANNOT_BE_CHANGED_IT_HAS_BEEN_APPROVED)


class ApproveBudgetForm(BaseApproveForm):
    def clean(self):
        super().clean()
        budget = self.target

        """Validate user access"""
        if not budget.reviewers.filter(id=self.author.id).exists():
            raise forms.ValidationError(
                Warnings.CURRENT_USER_IS_NOT_BUDGET_REVIEWER)

        incomes = budget.incomes.exists()
        expenses = budget.expenses.exists()

        if incomes == False or expenses == False:
            raise forms.ValidationError(
                Warnings.BUDGET_CANNOT_BE_APPROVED_NO_BUDGET_ITEMS)

        unapproved_incomes = budget.incomes.filter(
            approvement_id__isnull=True).exists()

        unapproved_expenses = budget.expenses.filter(
            approvement_id__isnull=True).exists()

        if unapproved_incomes or unapproved_expenses:
            raise forms.ValidationError(
                Warnings.BUDGET_CANNOT_BE_APPROVED_NO_APPROVED_BUDGET_ITEMS)

        return self.cleaned_data


class AddBudgetReviewerForm(
        forms.Form, InitialMixin, FormControlMixin):
    __initial__ = ['budget']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        InitialMixin.__init__(self)

        self.form.budget = forms.ModelChoiceField(
            Budget.objects, widget=forms.HiddenInput(), required=True)
        self.form.reviewer = user_model_choice_field(queryset=User.objects.filter(
            models.Q(volunteer_profile__fund=self.budget.fund) &
            ~models.Q(id__in=self.budget.reviewers.values('id'))), label='Reviewer')

        FormControlMixin.__init__(self)

    def clean(self):
        validate_modelform_field('budget', self.initial, self.cleaned_data)
        if should_be_approved(self.cleaned_data['budget']):
            raise forms.ValidationError(
                Warnings.BUDGET_CANNOT_BE_CHANGED_IT_HAS_BEEN_APPROVED)

        return self.cleaned_data

    def save(self):
        reviewer = self.cleaned_data['reviewer']
        self.budget.reviewers.add(reviewer)

        return reviewer


class EditBudgetItemForm(
        forms.Form, InitialMixin, FormControlMixin):
    __initial__ = ['target', 'budget']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        InitialMixin.__init__(self)

        self.form.notes = forms.CharField(widget=forms.Textarea(),
                                          label='Notes', required=False, initial=self.target.notes)
        self.form.reviewer = user_model_choice_field(
            queryset=self.budget.reviewers, label='Reviewer', initial=self.target.reviewer)
        self.order_fields(['reviewer'])

        FormControlMixin.__init__(self)

    def clean(self):
        reviewer = self.cleaned_data['reviewer']
        if should_be_approved(self.target):
            raise forms.ValidationError(
                Warning.BUDGET_ITEM_CANNOT_BE_CHANGED_IT_HAS_BEEN_APPROVED)

        if reviewer and not self.budget.reviewers.contains(reviewer):
            raise forms.ValidationError(
                Warnings.CURRENT_USER_IS_NOT_BUDGET_REVIEWER)

        return self.cleaned_data

    def save(self):
        self.target.reviewer = self.cleaned_data['reviewer']
        self.target.notes = self.cleaned_data['notes']

        self.target.save()

        if 'reviewer' in self.changed_data:
            budget_item_reviewer_assigned.send(
                sender=self.target.__class__,
                budget=self.budget,
                reviewer=self.cleaned_data['reviewer'],
                instance=self.target)

        return self.target
