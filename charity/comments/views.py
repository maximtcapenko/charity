from django.contrib.auth.decorators import login_required, user_passes_test
from django.db.models import Q
from django.core.paginator import Paginator
from django.shortcuts import redirect, get_object_or_404, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_GET

from commons import DEFAULT_PAGE_SIZE
from commons.functional import user_should_be_volunteer, wrap_dicts_page_to_objects_page, \
    get_fund_target_or_404
from .forms import CreateCommentForm
from .querysets import get_comments_with_reply_count_queryset
from .models import Comment


@user_passes_test(user_should_be_volunteer)
@require_http_methods(['GET', 'POST'])
def add_comment(request, model, id):
    content_type, target = get_fund_target_or_404(model, id, request.user.fund)
    return_url = f"{target.url}?tab=comments"
    initial = {
        'author': request.user,
        'fund': request.user.fund,
        'target': target,
        'target_content_type': content_type
    }
    if request.method == 'GET':
        form = CreateCommentForm(initial=initial)
        form.fields['notes'].widget.attrs.update({
            'rows': 0})
    else:
        form = CreateCommentForm(request.POST, initial=initial)
        if form.is_valid():
            form.save()
            return redirect(return_url)

    return render(request, 'add_comment.html', {
        'return_url': return_url,
        'title': 'Add new topic',
        'form': form,
        'fund': request.user.fund
    })


@user_passes_test(user_should_be_volunteer)
@require_http_methods(['GET', 'POST'])
def add_reply_to_comment(request, model, id, comment_id):
    target_content_type, target = get_fund_target_or_404(model, id, request.user.fund)
    return_url = f"{target.url}?tab=comments#{comment_id}"
    comment = get_object_or_404(target.comments, pk=comment_id)

    initial = {
        'author': request.user,
        'fund': request.user.fund,
        'target': target,
        'target_content_type': target_content_type,
        'reply': comment
    }
    if request.method == 'GET':
        form = CreateCommentForm(initial=initial)
        form.fields['notes'].widget.attrs.update({
            'rows': 0})
    else:
        form = CreateCommentForm(request.POST, initial=initial)
        if form.is_valid():
            form.save()
            return redirect(return_url)

    return render(request, 'add_reply.html', {
        'return_url': return_url,
        'title': 'Reply in topic',
        'form': form,
        'content_type': target_content_type,
        'target': target,
        'comment': comment,
        'fund': request.user.fund
    })


@user_passes_test(user_should_be_volunteer)
@login_required
@require_GET
def get_replies_for_comment(request, comment_id):
    fund = request.user.fund
    comments = Comment.objects.filter(
        Q(commented_wards__fund=fund) |
        Q(commented_tasks__project__fund=fund) |
        Q(commented_task_states__state_tasks__project__fund=fund)).distinct()
    replies = get_object_or_404(comments, pk=comment_id).replies.all()
    return render(request, 'partials/comment_replies.html', {
        'replies': replies
    })


@user_passes_test(user_should_be_volunteer)
@login_required
@require_GET
def get_comments_with_replies(request, model, target_id):
    target_content_type, target = get_fund_target_or_404(model, target_id, request.user.fund)
    queryset = get_comments_with_reply_count_queryset(target_content_type, target)
    paginator = Paginator(queryset, DEFAULT_PAGE_SIZE)

    page = wrap_dicts_page_to_objects_page(
        paginator.get_page(request.GET.get('page')), model=Comment)

    return render(request, 'partials/comments.html', {
        'content_type': target_content_type,
        'target': target,
        'items_count': paginator.count,
        'page': page
    })
