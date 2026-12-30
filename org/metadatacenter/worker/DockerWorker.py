"""Compatibility worker API; implementations live in docker_support."""
from org.metadatacenter.model.DockerDeploymentMode import DockerDeploymentMode
from org.metadatacenter.util.DockerImages import DockerImages
from org.metadatacenter.worker.Worker import Worker

from org.metadatacenter.docker_support.policy import (
    FRONTEND_COMPOSE_SERVICES,
    MICROSERVICE_COMPOSE_SERVICES,
)

from org.metadatacenter.docker_support import acceptance as _acceptance_component
from org.metadatacenter.docker_support import engine as _engine_component
from org.metadatacenter.docker_support import environment as _environment_component
from org.metadatacenter.docker_support import images as _images_component
from org.metadatacenter.docker_support import lifecycle as _lifecycle_component
from org.metadatacenter.docker_support import setup as _setup_component
from org.metadatacenter.docker_support import state as _state_component
from org.metadatacenter.docker_support import status as _status_component


class DockerWorker(Worker):
    @staticmethod
    def validate(environment=None):
        return _setup_component.validate(environment)

    @staticmethod
    def _docker_server_version():
        return _engine_component._docker_server_version()

    @staticmethod
    def _prepare_train_images(train, stack_names, pull, environment, services_by_stack=None):
        return _images_component._prepare_train_images(train, stack_names, pull, environment, services_by_stack)

    @staticmethod
    def _prepare_microservice_volumes(reference):
        return _images_component._prepare_microservice_volumes(reference)

    @staticmethod
    def _prepare_frontend_volumes(reference):
        return _images_component._prepare_frontend_volumes(reference)

    @staticmethod
    def _prepare_infrastructure_volumes(reference):
        return _images_component._prepare_infrastructure_volumes(reference)

    @staticmethod
    def _compose_containers(project_name):
        return _engine_component._compose_containers(project_name)

    @staticmethod
    def _container_report(container):
        return _status_component._container_report(container)

    @staticmethod
    def _deployment_state_path():
        return _state_component._deployment_state_path()

    @staticmethod
    def active_deployment():
        return _state_component.active_deployment()

    @staticmethod
    def running_compose_projects():
        return _engine_component.running_compose_projects()

    @staticmethod
    def _record_active_deployment(mode, train=None):
        return _state_component._record_active_deployment(mode, train)

    @staticmethod
    def _clear_active_deployment():
        return _state_component._clear_active_deployment()

    @staticmethod
    def active_train():
        return _state_component.active_train()

    @staticmethod
    def mode_environment(mode):
        return _environment_component.mode_environment(mode)

    @staticmethod
    def _container_snapshot(stack_names, environment=None):
        return _status_component._container_snapshot(stack_names, environment)

    @staticmethod
    def _ordered_status_services(stack_name, services):
        return _status_component._ordered_status_services(stack_name, services)

    @staticmethod
    def _snapshot_ready(snapshot):
        return _status_component._snapshot_ready(snapshot)

    @staticmethod
    def _render_snapshot(snapshot, mode):
        return _status_component._render_snapshot(snapshot, mode)

    @staticmethod
    def _backend_auth_error(timeout=10):
        return _acceptance_component._backend_auth_error(timeout)

    @staticmethod
    def status(mode=DockerDeploymentMode.FULL):
        return _status_component.status(mode)

    @staticmethod
    def build_images(images, local=False, train=None):
        return _images_component.build_images(images, local, train)

    @staticmethod
    def create_network():
        return _setup_component.create_network()

    @staticmethod
    def create_certificates_volume():
        return _setup_component.create_certificates_volume()

    @staticmethod
    def copy_certificates():
        return _setup_component.copy_certificates()

    @staticmethod
    def remove_containers():
        return _setup_component.remove_containers()

    @staticmethod
    def remove_images():
        return _setup_component.remove_images()

    @staticmethod
    def remove_network():
        return _setup_component.remove_network()

    @staticmethod
    def remove_volumes():
        return _setup_component.remove_volumes()

    @staticmethod
    def preflight(mode, environment):
        return _lifecycle_component.preflight(mode, environment)

    @staticmethod
    def start_all(mode, pull='never', timeout=600, train=None):
        return _lifecycle_component.start_all(mode, pull, timeout, train)

    @staticmethod
    def stop_all(mode=None):
        return _lifecycle_component.stop_all(mode)

    @staticmethod
    def start_infrastructure(detach=False, pull='never', train=None):
        return _lifecycle_component.start_infrastructure(detach, pull, train)

    @staticmethod
    def start_keycloak(detach=False, pull='never', train=None):
        return _lifecycle_component.start_keycloak(detach, pull, train)

    @staticmethod
    def start_microservices(detach=False, pull='never', train=None):
        return _lifecycle_component.start_microservices(detach, pull, train)

    @staticmethod
    def start_microservice(microservice, detach=False, pull='never', train=None):
        return _lifecycle_component.start_microservice(microservice, detach, pull, train)

    @staticmethod
    def start_frontends(detach=False, pull='never', train=None):
        return _lifecycle_component.start_frontends(detach, pull, train)

    @staticmethod
    def start_frontend(frontend, detach=False, pull='never', train=None):
        return _lifecycle_component.start_frontend(frontend, detach, pull, train)

    @staticmethod
    def start_admin(detach=False, pull='never', train=None):
        return _lifecycle_component.start_admin(detach, pull, train)

    @staticmethod
    def stop_infrastructure():
        return _lifecycle_component.stop_infrastructure()

    @staticmethod
    def stop_keycloak():
        return _lifecycle_component.stop_keycloak()

    @staticmethod
    def stop_microservices():
        return _lifecycle_component.stop_microservices()

    @staticmethod
    def stop_microservice(microservice):
        return _lifecycle_component.stop_microservice(microservice)

    @staticmethod
    def stop_frontends():
        return _lifecycle_component.stop_frontends()

    @staticmethod
    def stop_frontend(frontend):
        return _lifecycle_component.stop_frontend(frontend)

    @staticmethod
    def stop_admin():
        return _lifecycle_component.stop_admin()
