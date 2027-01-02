"""Cross-fund access: a volunteer must not reach another fund's records."""
import uuid
from io import BytesIO

from django.contrib.auth.models import Permission, User
from django.contrib.contenttypes.models import ContentType
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.http import Http404
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from PIL import Image

from budgets.forms import ApproveBudgetForm, BudgetItemApproveForm, CreateExpenseForm, \
    CreateIncomeForm
from budgets.messages import Warnings
from budgets.models import Budget, Income
from comments.models import Comment
from comments.views import get_replies_for_comment
from files.models import Attachment
from funds.models import Approvement, Contribution, Contributor, Fund, VolunteerProfile
from histories.models import History
from mailings.models import MailingGroup, MailingTemplate
from processes.forms import CreateProcessForm
from processes.models import Process
from projects.models import Project
from tasks.models import Task
from submissions.models import Submission
from wards.forms import AttachWardToTargetForm
from wards.models import Ward


def make_member(name):
    fund = Fund.objects.create(name=f'{name} fund')
    user = User.objects.create_user(username=name, password='password')
    VolunteerProfile.objects.create(user=user, fund=fund)
    return fund, user


class CrossFundAccessTest(TestCase):
    def setUp(self):
        self.fund, self.user = make_member('owner')
        self.other_fund, self.intruder = make_member('intruder')

        self.ward = Ward.objects.create(name='Ward', fund=self.fund, is_inactive=False)
        self.comment = Comment.objects.create(notes='private note', author=self.user)
        self.ward.comments.add(self.comment)
        # bulk_create skips save(), which would reach for blob storage
        self.file = Attachment.objects.bulk_create([Attachment(
            name='doc', author=self.user, fund=self.fund, size=1,
            type=Attachment.AttachmentType.IMG)])[0]
        self.ward.attachments.add(self.file)

    def login(self, user):
        self.client.force_login(user)

    def test_comments_are_limited_to_own_fund(self):
        urls = [
            reverse('comments:get_comments_with_replies', args=['ward', self.ward.id]),
            reverse('comments:add_generic_comment', args=['ward', self.ward.id]),
            reverse('comments:add_reply_to_comment', args=['ward', self.ward.id, self.comment.id]),
        ]
        self.login(self.intruder)
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 404, url)

        self.login(self.user)
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_replies_are_limited_to_own_fund(self):
        # called directly: pages render replies with `render_partial`
        request = RequestFactory().get('/')
        request.user = self.intruder
        with self.assertRaises(Http404):
            get_replies_for_comment(request, comment_id=self.comment.id)

        request.user = self.user
        response = get_replies_for_comment(request, comment_id=self.comment.id)
        self.assertEqual(response.status_code, 200)

    def test_reply_cannot_join_another_funds_comment(self):
        own_ward = Ward.objects.create(name='Other ward', fund=self.other_fund, is_inactive=False)
        self.login(self.intruder)
        url = reverse('comments:add_reply_to_comment', args=['ward', own_ward.id, self.comment.id])
        self.assertEqual(self.client.post(url, {'notes': 'hi', 'reply': self.comment.id}).status_code, 404)

    def test_files_are_limited_to_own_fund(self):
        self.login(self.intruder)
        self.assertEqual(self.client.get(reverse('files:get_file', args=[self.file.id])).status_code, 404)
        url = reverse('files:remove_file', args=[self.file.id, 'ward', self.ward.id])
        self.assertEqual(self.client.post(url).status_code, 404)
        url = reverse('files:attach_file', args=['ward', self.ward.id])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertTrue(Attachment.objects.filter(pk=self.file.pk).exists())

    def test_fund_and_process_details(self):
        process = Process.objects.create(name='Process', fund=self.fund, is_inactive=False)
        urls = [
            reverse('funds:get_details', args=[self.fund.id]),
            reverse('processes:get_details', args=[process.id]),
        ]
        self.login(self.intruder)
        for url in urls:
            self.assertEqual(self.client.get(url).status_code, 404, url)

    def test_history_is_limited_to_own_fund(self):
        History.objects.create(author=self.user, name='secret', target_id=self.ward.id)
        self.login(self.intruder)
        response = self.client.get(reverse('histories:get_list'))
        self.assertEqual(response.context['items_count'], 0)

        self.login(self.user)
        response = self.client.get(reverse('histories:get_list'))
        self.assertEqual(response.context['items_count'], 1)

    def test_submission_logs(self):
        group = MailingGroup.objects.create(name='g', fund=self.fund, author=self.user)
        template = MailingTemplate.objects.create(
            name='t', fund=self.fund, author=self.user, template='x', subject='s',
            content_type_id=1)
        submission = Submission.objects.create(
            name='s', fund=self.fund, author=self.user, is_draft=True,
            mailing_group=group, mailing_template=template)
        self.login(self.intruder)
        url = reverse('submissions:get_submission_logs_ajax', args=[submission.id, uuid.uuid4()])
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_another_funds_ward_cannot_be_attached(self):
        target = Submission(fund=self.other_fund)
        form = AttachWardToTargetForm({'ward': self.ward.id}, initial={'target': target})
        self.assertFalse(form.is_valid())

    def test_another_funds_contribution_cannot_be_used(self):
        contributor = Contributor.objects.create(name='c', fund=self.fund, is_internal=False, is_company=False)
        contribution = Contribution.objects.create(
            fund=self.fund, author=self.user, contributor=contributor,
            amount=100, contribution_date='2026-01-01T00:00:00Z')
        budget = Budget.objects.create(
            name='b', fund=self.other_fund, author=self.intruder, manager=self.intruder)
        form = CreateIncomeForm(
            {'contribution': contribution.id, 'amount': 10},
            initial={'budget': budget, 'author': self.intruder})
        self.assertFalse(form.is_valid())
        self.assertIn('contribution', form.errors)

    def test_posted_fund_is_ignored(self):
        form = CreateProcessForm(
            {'name': 'p', 'fund': self.fund.id}, initial={'fund': self.other_fund})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().fund, self.other_fund)


class VolunteerApprovalTest(TestCase):
    def setUp(self):
        self.fund, self.user = make_member('owner')
        self.pending = User.objects.create_user(username='pending', password='password')
        self.client.force_login(self.user)
        self.url = reverse('funds:add_volunteer')

    def add_pending(self):
        return self.client.post(self.url, {'user': self.pending.id, 'fund': self.fund.id})

    def test_volunteer_without_permission_cannot_approve(self):
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.add_pending().status_code, 403)
        self.assertFalse(VolunteerProfile.objects.filter(user=self.pending).exists())

    def test_permitted_volunteer_can_approve(self):
        self.user.user_permissions.add(
            Permission.objects.get(codename='add_volunteerprofile'))
        self.assertEqual(self.add_pending().status_code, 302)
        self.assertEqual(VolunteerProfile.objects.get(user=self.pending).fund, self.fund)


class ApprovedBudgetTest(TestCase):
    def setUp(self):
        self.fund, self.user = make_member('owner')
        approvement = Approvement.objects.create(
            author=self.user, fund=self.fund, is_rejected=False)
        self.budget = Budget.objects.create(
            name='b', fund=self.fund, author=self.user, manager=self.user,
            approvement=approvement)
        self.budget.reviewers.add(self.user)

    def test_income_is_rejected(self):
        contributor = Contributor.objects.create(
            name='c', fund=self.fund, is_internal=False, is_company=False)
        contribution = Contribution.objects.create(
            fund=self.fund, author=self.user, contributor=contributor,
            amount=100, contribution_date='2026-01-01T00:00:00Z')
        form = CreateIncomeForm(
            {'contribution': contribution.id, 'amount': 10, 'reviewer': self.user.id},
            initial={'budget': self.budget, 'author': self.user})
        self.assertFalse(form.is_valid())
        self.assertIn(Warnings.INCOME_CANNOT_BE_ADDED_BUDGET_HAS_BEEN_APPROVED,
                      form.non_field_errors())

    def test_expense_is_rejected(self):
        project = Project.objects.create(
            name='p', fund=self.fund, author=self.user, leader=self.user)
        process = Process.objects.create(name='Process', fund=self.fund, is_inactive=False)
        task = Task.objects.create(
            name='t', project=project, process=process, author=self.user,
            assignee=self.user, estimated_expense_amount=10, order_position=0, is_high_priority=False)
        form = CreateExpenseForm(
            {'reviewer': self.user.id},
            initial={'budget': self.budget, 'project': project,
                     'task': task, 'author': self.user})
        self.assertFalse(form.is_valid())
        self.assertIn(Warnings.EXPENSE_CANNOT_BE_ADDED_BUDGET_HAS_BEEN_APPROVED,
                      form.non_field_errors())


class ReapprovalTest(TestCase):
    def setUp(self):
        self.fund, self.user = make_member('owner')
        self.budget = Budget.objects.create(
            name='b', fund=self.fund, author=self.user, manager=self.user)
        self.budget.reviewers.add(self.user)

    def approval(self):
        return Approvement.objects.create(
            author=self.user, fund=self.fund, is_rejected=False)

    def form(self, form_class, target):
        return form_class({'notes': '', 'is_rejected': True}, initial={
            'author': self.user, 'fund': self.fund, 'target': target, 'url': '/'})

    def test_approved_budget_cannot_be_reviewed_again(self):
        self.budget.approvement = self.approval()
        self.budget.save()
        form = self.form(ApproveBudgetForm, self.budget)
        self.assertFalse(form.is_valid())
        self.assertIn(Warnings.BUDGET_ITEM_HAS_BEEN_ALREADY_APPROVED, form.non_field_errors())

    def test_approved_income_cannot_be_reviewed_again(self):
        contributor = Contributor.objects.create(
            name='c', fund=self.fund, is_internal=False, is_company=False)
        contribution = Contribution.objects.create(
            fund=self.fund, author=self.user, contributor=contributor,
            amount=100, contribution_date='2026-01-01T00:00:00Z')
        income = Income.objects.create(
            budget=self.budget, contribution=contribution, amount=10,
            author=self.user, reviewer=self.user, approvement=self.approval())
        form = self.form(BudgetItemApproveForm, income)
        self.assertFalse(form.is_valid())
        self.assertIn(Warnings.BUDGET_ITEM_HAS_BEEN_ALREADY_APPROVED, form.non_field_errors())


class ExcessPayoutTest(TestCase):
    def setUp(self):
        self.fund, self.user = make_member('owner')
        self.budget = Budget.objects.create(
            name='b', fund=self.fund, author=self.user, manager=self.user)
        self.internal = Contributor.objects.create(
            name='internal', fund=self.fund, is_internal=True, is_company=False)
        donor = Contributor.objects.create(
            name='c', fund=self.fund, is_internal=False, is_company=False)
        contribution = Contribution.objects.create(
            fund=self.fund, author=self.user, contributor=donor,
            amount=100, contribution_date='2026-01-01T00:00:00Z')
        Income.objects.create(
            budget=self.budget, contribution=contribution, amount=40,
            author=self.user, approvement=self.approval())
        self.url = reverse('budgets:add_budget_excess_contribution', args=[self.budget.id])
        self.client.force_login(self.user)

    def approval(self):
        return Approvement.objects.create(
            author=self.user, fund=self.fund, is_rejected=False)

    def approve_budget(self):
        self.budget.approvement = self.approval()
        self.budget.save()

    def pay(self):
        return self.client.post(
            self.url, {'contributor': self.internal.id, 'fund': self.fund.id})

    def payouts(self):
        return Contribution.objects.filter(contributor=self.internal)

    def test_unapproved_budget(self):
        self.pay()
        self.assertFalse(self.payouts().exists())

    def test_paid_only_once(self):
        self.approve_budget()
        self.assertEqual(self.pay().status_code, 302)
        response = self.pay()
        self.assertIn(Warnings.PAYOUT_ALREADY_MADE, response.context['form'].non_field_errors())
        self.assertEqual([c.amount for c in self.payouts()], [40])

    def test_only_budget_owner(self):
        self.approve_budget()
        other = User.objects.create_user(username='other', password='password')
        VolunteerProfile.objects.create(user=other, fund=self.fund)
        self.client.force_login(other)
        self.assertIn('message=', self.pay().url)
        self.assertFalse(self.payouts().exists())


class TransactionSettingsTest(TestCase):
    def test_requests_are_atomic(self):
        self.assertTrue(connection.settings_dict['ATOMIC_REQUESTS'])


def image():
    buffer = BytesIO()
    Image.new('RGB', (10, 10)).save(buffer, format='PNG')
    return SimpleUploadedFile('cover.png', buffer.getvalue(), content_type='image/png')


@override_settings(STORAGES={
    'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class OwnFundFormsStillSaveTest(TestCase):
    """Locked hidden fields are filled from the server side, not from POST."""

    def setUp(self):
        self.fund, self.user = make_member('owner')
        self.client.force_login(self.user)

    def post(self, view, data, args=None):
        response = self.client.post(reverse(view, args=args), data)
        errors = response.context['form'].errors if response.status_code == 200 else None
        self.assertEqual(response.status_code, 302, errors)

    def test_create_and_edit_through_views(self):
        self.post('wards:create', {'name': 'Ward', 'cover': image()})
        ward = Ward.objects.get(name='Ward')
        self.assertEqual(ward.fund, self.fund)
        self.post('wards:edit_details', {'name': 'Renamed'}, [ward.id])

        self.post('projects:create', {'name': 'Project', 'leader': self.user.id})
        project = Project.objects.get(name='Project')
        self.assertEqual((project.fund, project.author), (self.fund, self.user))
        self.post('projects:update', {'name': 'Edited', 'leader': self.user.id}, [project.id])

        self.post('processes:create', {'name': 'Process'})
        process = Process.objects.get(name='Process')
        self.post('processes:create_state', {'name': 'State'}, [process.id])

        self.post('mailings:add_template', {
            'name': 't', 'subject': 's', 'template': 'x',
            'content_type': ContentType.objects.get_for_model(Ward).id})
        group = MailingGroup.objects.create(name='g', fund=self.fund, author=self.user)
        self.post('submissions:add_submission', {
            'name': 'Submission', 'mailing_group': group.id,
            'mailing_template': MailingTemplate.objects.get(name='t').id})

        self.post('comments:add_generic_comment', {'notes': 'hello'}, ['ward', ward.id])
        self.assertEqual(ward.comments.get().author, self.user)

        self.post('customfields:add_custom_field', {'label': 'Age', 'name': 'age', 'field_type': 'int'})

    def test_income_from_own_contribution(self):
        contributor = Contributor.objects.create(
            name='c', fund=self.fund, is_internal=False, is_company=False)
        contribution = Contribution.objects.create(
            fund=self.fund, author=self.user, contributor=contributor,
            amount=100, contribution_date='2026-01-01T00:00:00Z')
        budget = Budget.objects.create(
            name='b', fund=self.fund, author=self.user, manager=self.user)
        budget.reviewers.add(self.user)
        form = CreateIncomeForm(
            {'contribution': contribution.id, 'amount': 10, 'reviewer': self.user.id},
            initial={'budget': budget, 'author': self.user})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().budget, budget)
