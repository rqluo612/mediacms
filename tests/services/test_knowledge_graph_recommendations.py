import os
import subprocess
import sys
import uuid
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from actions.models import MediaAction, UserBehaviorLog
from files.models import Category, Media, Playlist, PlaylistMedia, Tag
from files.recommendation_attribution import read_recommendation_attribution
from files.recommendation_config import resolve_strategy
from files.services import knowledge_graph_recommendations as kg
from files.services.recommendations import get_recommended_media
from users.models import User


class KnowledgeGraphMathTests(SimpleTestCase):
    def test_distinct_typed_paths_and_multiple_seed_accumulation(self):
        tag, category, author = ('tag', 1), ('category', 1), ('author', 1)
        graph = {1: [tag, tag, category, author], 2: {tag}, 3: {tag, category, author}, 4: {('tag', 2)}}
        # Seed 1 contributes three distinct paths to 3, seed 2 contributes one.
        scores = kg.score_candidates(graph, {1, 2})
        self.assertEqual(scores[3], 4)
        self.assertEqual(scores[2], 2)
        self.assertNotIn(4, scores)
        self.assertEqual(kg.score_candidates(graph, {99}), {})
        self.assertEqual(kg.score_candidates({}, {1}), {})

    def test_strategy_dispatch_and_environment_loader(self):
        self.assertEqual(resolve_strategy('kg'), 'kg')
        request = RequestFactory().get('/')
        request.user = AnonymousUser()
        with self.settings(RECOMMENDATION_STRATEGY='kg'), patch.object(kg, 'get_knowledge_graph_recommendations', return_value=[]) as strategy, patch(
            'files.services.recommendations._get_original_recommendations'
        ) as original:
            get_recommended_media(request, 3, current_media_id=9)
            strategy.assert_called_once_with(request.user, 3, 9)
            original.assert_not_called()
        result = subprocess.run(
            [sys.executable, '-c', 'import cms.settings as s; assert s.RECOMMENDATION_STRATEGY == "kg"'],
            env=dict(os.environ, RECOMMENDATION_STRATEGY='kg'),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


@override_settings(RECOMMENDATION_STRATEGY='kg')
class KnowledgeGraphTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='kg-viewer')
        self.author = User.objects.create_user(username='kg-author')
        self.other_author = User.objects.create_user(username='kg-other-author')
        self.request = RequestFactory().get('/')
        self.request.user = self.user
        self.tag = Tag.objects.create(title='coffee')
        self.category = Category.objects.create(title='food')
        self.seed = self.media('seed', user=self.author, tags=[self.tag], categories=[self.category])
        self.match = self.media('tag match', tags=[self.tag])
        self.popular = self.media('popular', views=999)
        MediaAction.objects.create(user=self.user, media=self.seed, action='watch')

    def media(self, title, tags=(), categories=(), **fields):
        values = dict(
            user=self.other_author,
            title=title,
            friendly_token=uuid.uuid4().hex,
            media_file='original/kg-test.mp4',
            media_type='video',
            state='public',
            encoding_status='success',
            is_reviewed=True,
            listable=True,
        )
        values.update(fields)
        media = Media(**values)
        Media.objects.bulk_create([media])
        media.tags.set(tags)
        media.category.set(categories)
        return media

    def result(self, **kwargs):
        return get_recommended_media(self.request, **kwargs)

    def test_all_relation_types_scores_and_stable_id_ties(self):
        both = self.media('three paths', user=self.author, tags=[self.tag], categories=[self.category])
        category = self.media('category path', categories=[self.category])
        author = self.media('author path', user=self.author)
        result = self.result()
        self.assertEqual([m.pk for m in result], [both.pk, self.match.pk, category.pk, author.pk, self.popular.pk])
        self.assertEqual([m.recommendation_algorithm_id for m in result], ['KG'] * 4 + ['LEGACY'])
        self.assertEqual([m.recommendation_algorithm_version for m in result], [kg.ALGORITHM_VERSION] * 4 + [''])

    def test_duplicate_behavior_has_no_weight_and_dislike_wins(self):
        for action in ('watch', 'like', 'like'):
            MediaAction.objects.create(user=self.user, media=self.seed, action=action)
        for title in ('first', 'second'):
            playlist = Playlist.objects.create(user=self.user, title=title)
            PlaylistMedia.objects.create(playlist=playlist, media=self.seed)
        self.assertEqual(kg.user_history(self.user), ({self.seed.pk}, {self.seed.pk}))
        graph = {self.seed.pk: {('tag', self.tag.pk)}, self.match.pk: {('tag', self.tag.pk)}}
        self.assertEqual(kg.score_candidates(graph, kg.user_history(self.user)[0])[self.match.pk], 1)
        MediaAction.objects.create(user=self.user, media=self.seed, action='dislike')
        self.assertEqual(kg.user_history(self.user), (set(), {self.seed.pk}))
        self.assertTrue(all(m.recommendation_algorithm_id == 'LEGACY' for m in self.result()))

    def test_playlist_removal_is_visible_next_request(self):
        MediaAction.objects.filter(user=self.user).delete()
        playlist = Playlist.objects.create(user=self.user, title='current')
        item = PlaylistMedia.objects.create(playlist=playlist, media=self.seed)
        self.assertEqual(self.result()[0].recommendation_algorithm_id, 'KG')
        item.delete()
        self.assertEqual(kg.user_history(self.user), (set(), set()))
        self.assertTrue(all(m.recommendation_algorithm_id == 'LEGACY' for m in self.result()))

    def test_only_eligible_videos_participate_as_candidates_and_seeds(self):
        for fields in (
            {'state': 'private'},
            {'state': 'unlisted'},
            {'is_reviewed': False},
            {'encoding_status': 'pending'},
            {'listable': False},
            {'media_type': 'audio'},
            {'media_type': 'image'},
            {'media_type': 'pdf'},
        ):
            invalid = self.media('invalid', tags=[self.tag], views=9999, **fields)
            MediaAction.objects.create(user=self.user, media=invalid, action='like')
        with patch.object(kg, 'score_candidates', wraps=kg.score_candidates) as score:
            self.assertEqual([m.pk for m in self.result()], [self.match.pk, self.popular.pk])
        self.assertEqual(set(score.call_args.args[0]), {self.seed.pk, self.match.pk, self.popular.pk})
        Media.objects.filter(pk=self.seed.pk).update(state='private')
        self.assertTrue(all(m.recommendation_algorithm_id == 'LEGACY' for m in self.result()))

    def test_object_permissions_filter_both_seeds_and_candidates(self):
        with patch.object(kg.IsUserOrEditor, 'has_object_permission', side_effect=lambda request, view, media: media.pk != self.match.pk):
            self.assertEqual([m.pk for m in self.result()], [self.popular.pk])
        with patch.object(kg.IsUserOrEditor, 'has_object_permission', side_effect=lambda request, view, media: media.pk != self.seed.pk):
            self.assertTrue(all(m.recommendation_algorithm_id == 'LEGACY' for m in self.result()))

    def test_rbac_and_course_categories_are_not_graph_entities(self):
        self.seed.tags.clear()
        self.seed.category.clear()
        rbac = Category.objects.create(title='restricted', is_rbac_category=True)
        course = Category.objects.create(title='course', is_lms_course=True)
        self.seed.category.set([rbac, course])
        self.match.tags.clear()
        self.match.category.set([rbac, course])
        self.assertTrue(all(m.recommendation_algorithm_id == 'LEGACY' for m in self.result()))
        self.seed.category.add(self.category)
        self.match.category.add(self.category)
        self.assertEqual(self.result()[0].recommendation_algorithm_id, 'KG')

    def test_all_behavior_and_current_exclusions_apply_before_limit(self):
        for action in ('watch', 'like', 'dislike'):
            media = self.media(action, tags=[self.tag])
            MediaAction.objects.create(user=self.user, media=media, action=action)
        playlist = Playlist.objects.create(user=self.user, title='saved')
        saved = self.media('saved', tags=[self.tag])
        PlaylistMedia.objects.create(playlist=playlist, media=saved)
        current = self.media('current', tags=[self.tag])
        result = self.result(limit=1, current_media_id=current.pk)
        self.assertEqual([m.pk for m in result], [self.match.pk])
        self.assertEqual([m.pk for m in self.result(limit=1, current_media_id=self.match.pk)], [current.pk])

    def test_exhaustion_and_zero_limit_do_not_reintroduce_seen_videos(self):
        for media in (self.match, self.popular):
            MediaAction.objects.create(user=self.user, media=media, action='watch')
        self.assertEqual(self.result(), [])
        with self.assertNumQueries(0):
            self.assertEqual(self.result(limit=0), [])
            self.assertEqual(self.result(limit=-1), [])

    def test_anonymous_and_no_history_use_popularity(self):
        MediaAction.objects.filter(user=self.user).delete()
        self.assertEqual(self.result(limit=1)[0].pk, self.popular.pk)
        self.request.user = AnonymousUser()
        self.assertEqual(kg.user_history(self.request.user), (set(), set()))
        result = self.result()
        self.assertEqual(result[0].pk, self.popular.pk)
        self.assertTrue(all(m.recommendation_algorithm_id == 'LEGACY' for m in result))

    def test_no_title_or_description_similarity_is_used(self):
        self.seed.tags.clear()
        Media.objects.filter(pk=self.popular.pk).update(title=self.seed.title, description=self.seed.description)
        self.assertTrue(all(m.recommendation_algorithm_id == 'LEGACY' for m in self.result()))

    def test_metadata_changes_are_visible_without_cache_or_tasks(self):
        with patch('django.core.cache.cache.get', side_effect=AssertionError('cache read')), patch('django.core.cache.cache.set', side_effect=AssertionError('cache write')), patch(
            'files.tasks.build_association_rules.app.send_task', side_effect=AssertionError('background task')
        ):
            self.assertEqual(self.result()[0].pk, self.match.pk)
            self.match.tags.clear()
            self.assertTrue(all(m.recommendation_algorithm_id == 'LEGACY' for m in self.result()))
            self.match.category.add(self.category)
            self.assertEqual(self.result()[0].recommendation_algorithm_id, 'KG')
            self.match.category.clear()
            Media.objects.filter(pk=self.match.pk).update(user=self.author)
            self.assertEqual(self.result()[0].recommendation_algorithm_id, 'KG')

    def test_query_count_is_bounded_as_catalogue_grows(self):
        for _ in range(12):
            self.media('extra', tags=[self.tag], categories=[self.category])
        with CaptureQueriesContext(connection) as queries:
            result = self.result()
        self.assertEqual(len(result), 14)
        self.assertLessEqual(len(queries), 5)

    def test_list_autoplay_signed_kg_and_legacy_playback_attribution(self):
        self.client.force_login(self.user)
        response = self.client.get('/api/v1/media?show=recommended')
        self.assertEqual(response.status_code, 200)
        items = response.json()['results']
        self.assertEqual([item['behavior_context']['algorithm_id'] for item in items], ['KG', 'LEGACY'])
        detail = self.client.get('/api/v1/media/' + self.seed.friendly_token)
        self.assertEqual(detail.status_code, 200)
        next_video = detail.json()['autoplay_next']
        self.assertEqual(next_video['friendly_token'], self.match.friendly_token)
        self.assertEqual(next_video['behavior_context']['algorithm_id'], 'KG')
        session = self.client.post('/api/v1/behavior/sessions', {'client_session_id': str(uuid.uuid4())}, content_type='application/json').json()['session_id']
        for rank, (item, algorithm, version) in enumerate(zip(items, ['KG', 'LEGACY'], [kg.ALGORITHM_VERSION, '']), 1):
            context = item['behavior_context']
            verified = read_recommendation_attribution(context['attribution_token'], self.user, item['friendly_token'])
            self.assertEqual((verified['algorithm_id'], verified['algorithm_version'], verified['recommendation_rank']), (algorithm, version, rank))
            response = self.client.post(
                '/api/v1/behavior/interactions', {'session_id': session, 'video_id': item['friendly_token'], 'recommendation_context': context['attribution_token']}, content_type='application/json'
            )
            self.assertEqual(response.status_code, 201)
            log = UserBehaviorLog.objects.get(interaction_id=response.json()['interaction_id'])
            self.assertEqual((log.algorithm_id, log.algorithm_version, log.recommendation_rank), (algorithm, version, rank))
            self.assertEqual(str(log.recommendation_request_id), context['recommendation_request_id'])
            self.assertIn('rc=', item['url'])
