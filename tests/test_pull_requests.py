"""Workspace PR actions bind approvals to the exact project, action and head."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from agent.github import GitHub
from agent.pull_requests import PullRequests
from provider import APIError


HEAD = 'a' * 40


class PullRequestTests(unittest.TestCase):
    def setUp(self):
        self.router = SimpleNamespace(git=Mock(), github=Mock(), policy=Mock(), projects=Mock(), manager=Mock())
        self.router.git.call.side_effect = self.git
        self.router.github.execute.side_effect = self.github
        self.router.policy.decision.return_value = 'ask'
        self.router.projects.get.return_value = {'config':{'internet':True}}
        self.flow = PullRequests(self.router)

    def git(self, project, run, argv, *, internal=False):
        value = 'git@github.com:owner/repo.git' if argv[0]=='remote' else 'topic'
        return {'stdout':value, 'exit_code':0}

    def github(self, tool, args):
        if tool == 'github_read_pr':
            return {'data':{'head':{'sha':HEAD}}}
        return {'data':{'merged':True}}

    def test_merge_requires_matching_one_time_approval_and_expected_head(self):
        request = {'project_id':'project','action':'merge','number':1,'method':'squash','expected_head':HEAD}
        ticket = self.flow.post(request)['approval']
        self.assertFalse(any(call.args[0]=='github_merge_pr' for call in self.router.github.execute.call_args_list))
        with self.assertRaises(APIError):
            self.flow.post(dict(request, method='rebase', approval=ticket))
        ticket = self.flow.post(request)['approval']
        self.assertTrue(self.flow.post(dict(request, approval=ticket))['data']['merged'])
        self.router.github.execute.assert_called_with('github_merge_pr',
            {'repo':'owner/repo','number':1,'method':'squash','expected_head':HEAD})
        with self.assertRaises(APIError):
            self.flow.post(dict(request, approval=ticket))
        with self.assertRaises(APIError):
            self.flow.post(dict(request, expected_head='b'*40))

    def test_review_is_plan_only_and_does_not_post(self):
        self.flow.post({'project_id':'project','action':'review','number':1,'expected_head':HEAD})
        kwargs = self.router.manager.create_headless.call_args.args[0]
        self.assertTrue(kwargs['plan'])
        self.assertIn(HEAD,kwargs['prompt'])
        self.assertEqual([call.args[0] for call in self.router.github.execute.call_args_list], ['github_read_pr'])

    def test_changed_files_filter_private_paths_and_paginate(self):
        github = GitHub(None)
        with patch.object(github,'token',return_value='fixture'), patch('agent.github.github_request',return_value=[
            {'filename':'src/main.py','patch':'+ready','status':'modified'},
            {'filename':'.env','patch':'+private'},
        ]) as call:
            result = github.execute('github_pr_files',{'repo':'owner/repo','number':5,'page':2,'page_size':2})
        self.assertEqual(result['data'], [{'filename':'src/main.py','patch':'+ready','status':'modified'}])
        self.assertEqual(result['next_page'],3)
        self.assertEqual(call.call_args.args[2],'/repos/owner/repo/pulls/5/files')
