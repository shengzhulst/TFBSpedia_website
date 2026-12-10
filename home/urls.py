# home/urls.py
from django.urls import path, include
from rest_framework.routers import DefaultRouter
from . import views

router = DefaultRouter()
router.register(r'api/tfbs', views.TFBSViewSet, basename='tfbs')
router.register(r'api/batch-tfbs', views.BatchTFBSViewSet, basename='batch-tfbs')

urlpatterns = [
    path('', views.index, name='index'),
    path('search/', views.search_results, name='search_results'),
    path('batch-search/', views.batch_search, name='batch_search'),
    path('batch-results/', views.batch_results, name='batch_results'),
    path('api/tfbs/download/', views.download_results, name='download_results'),
    path('api/batch-tfbs/download/', views.download_batch_results, name='download_batch_results'),
    path('tfbs-details/<int:pk>/', views.tfbs_details, name='tfbs_details'),
    path('tfbs-details/<int:pk>/specific-tf/download/', views.download_specific_tf_sites,
         name='download_specific_tf_sites'),
    path('evaluation-metrics/', views.evaluation_metrics, name='evaluation_metrics'),
    path('about/', views.about, name='about'),
    path('downloads/tf-list/', views.download_tf_list, name='download_tf_list'),
    path('downloads/example/<str:name>', views.download_example, name='download_example'),
    path('api/tf-names/', views.get_all_tf_names, name='get_all_tf_names'),
    path('api/cell-tissues/', views.get_all_cell_tissues, name='get_all_cell_tissues'),

    # Public REST API.  Versioned so the internal endpoints above, which serve
    # the site's own tables, can keep changing without breaking callers.
    path('api/v1/', views.api_root, name='api_root'),
    path('api/v1/regions/', views.api_regions, name='api_regions'),
    path('api/v1/tfs/', views.api_tfs, name='api_tfs'),
    path('api/v1/cell-types/', views.api_cell_types, name='api_cell_types'),
    path('api/v1/species/', views.api_species, name='api_species'),
    path('api/docs/', views.api_docs, name='api_docs'),
    path('', include(router.urls)),
]