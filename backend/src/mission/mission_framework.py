"""Mission Framework for PyRoboSimulator - Phase 4.3.

Enables specification, planning, execution, and monitoring of robotic missions.
Integrates with LLM for natural language mission definition and planning.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)


class MissionStatus(Enum):
    """Mission execution status."""

    PLANNING = "planning"
    READY = "ready"
    EXECUTING = "executing"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    ABORTED = "aborted"


class TaskStatus(Enum):
    """Individual task status."""

    PENDING = "pending"
    ACTIVE = "active"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass
class Constraint:
    """Mission constraint."""

    name: str
    type: str  # "distance", "time", "energy", "visibility", etc
    value: float
    tolerance: float = 0.1
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Task:
    """Atomic mission task."""

    task_id: str
    name: str
    description: str
    action: str  # "navigate", "pick", "place", "inspect", etc
    parameters: Dict[str, Any]
    dependencies: List[str] = field(default_factory=list)  # task_ids
    status: TaskStatus = TaskStatus.PENDING
    start_time: Optional[float] = None
    end_time: Optional[float] = None
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


@dataclass
class MissionPlan:
    """Executable mission plan."""

    mission_id: str
    name: str
    description: str
    robot_name: str
    tasks: List[Task]
    constraints: List[Constraint]
    environment: str
    region: str
    expected_duration_sec: float
    created_timestamp: float = field(default_factory=lambda: datetime.now().timestamp())
    metadata: Dict[str, Any] = field(default_factory=dict)

    def get_task(self, task_id: str) -> Optional[Task]:
        """Get task by ID."""
        for task in self.tasks:
            if task.task_id == task_id:
                return task
        return None

    def get_next_ready_task(self) -> Optional[Task]:
        """Get next task ready to execute."""
        for task in self.tasks:
            if task.status != TaskStatus.PENDING:
                continue

            # Check if dependencies are met
            deps_met = all(
                (dep := self.get_task(dep_id)) is not None and dep.status == TaskStatus.COMPLETED
                for dep_id in task.dependencies
            )

            if deps_met:
                return task

        return None

    def get_completed_count(self) -> int:
        """Get number of completed tasks."""
        return sum(1 for t in self.tasks if t.status == TaskStatus.COMPLETED)


class MissionPlanner:
    """Plans missions from natural language descriptions or structured specs."""

    def __init__(self, parser: Optional[Callable[[str], List[Dict[str, Any]]]] = None):
        """Initialize planner.

        Args:
            parser: Turns a mission sentence into task specifications, as
                `plan_from_spec` takes them (e.g. a call to a language model).
        """
        self._parser = parser
        self._plan_counter = 0

    def plan_from_natural_language(
        self,
        natural_language_mission: str,
        robot_name: str,
        environment: str,
        region: str,
        constraints: Optional[List[Constraint]] = None,
    ) -> MissionPlan:
        """Plan mission from natural language description.

        Example input:
        "Navigate to the warehouse entrance, pick up a box, and deliver it to
         the storage area. Avoid humans. Return to start when battery low."

        The sentence is understood by the `parser` given to the planner; there
        is none by default.

        Args:
            natural_language_mission: Mission description
            robot_name: Robot name
            environment: Environment type
            region: Geographic region
            constraints: Additional constraints

        Returns:
            Executable mission plan

        Raises:
            NotImplementedError: If the planner has no parser
            ValueError: If the parser finds no task in the description
        """
        if self._parser is None:
            raise NotImplementedError(
                "No natural-language mission parser is configured. Pass one to "
                "MissionPlanner(parser=...), or describe the tasks with plan_from_spec()."
            )
        logger.info(f"Planning mission for {robot_name}: {natural_language_mission[:50]}...")

        tasks = self._parser(natural_language_mission)
        if not tasks:
            raise ValueError(f"No tasks found in mission: {natural_language_mission!r}")
        plan = self.plan_from_spec(
            {
                "name": "Autonomous Mission",
                "description": natural_language_mission,
                "tasks": tasks,
                "environment": environment,
                "region": region,
            },
            robot_name,
        )
        plan.constraints = constraints or []
        return plan

    def plan_from_spec(
        self,
        mission_spec: Dict[str, Any],
        robot_name: str,
    ) -> MissionPlan:
        """Plan mission from structured specification.

        Args:
            mission_spec: Mission specification dict
            robot_name: Robot name

        Returns:
            Executable mission plan
        """
        self._plan_counter += 1

        # Parse spec to tasks
        tasks = [
            Task(
                task_id=task_spec.get("id", f"task_{i}"),
                name=task_spec.get("name", f"Task {i}"),
                description=task_spec.get("description", ""),
                action=task_spec.get("action", "navigate"),
                parameters=task_spec.get("parameters", {}),
                dependencies=task_spec.get("dependencies", []),
            )
            for i, task_spec in enumerate(mission_spec.get("tasks", []))
        ]

        plan = MissionPlan(
            mission_id=f"mission_{self._plan_counter}",
            name=mission_spec.get("name", "Mission"),
            description=mission_spec.get("description", ""),
            robot_name=robot_name,
            tasks=tasks,
            constraints=[
                Constraint(
                    name=c.get("name", "constraint"),
                    type=c.get("type", "distance"),
                    value=c.get("value", 0.0),
                )
                for c in mission_spec.get("constraints", [])
            ],
            environment=mission_spec.get("environment", "unknown"),
            region=mission_spec.get("region", "unknown"),
            expected_duration_sec=mission_spec.get("expected_duration_sec", 600.0),
        )

        logger.info(f"Generated plan from spec with {len(tasks)} tasks")
        return plan


#: Carries out one task: `handler(backend, robot_name, task)`. It drives the
#: robot, checks the outcome in the simulator, and returns the result. It raises
#: if the task was not accomplished.
ActionHandler = Callable[[Any, str, Task], Optional[Dict[str, Any]]]


class MissionExecutor:
    """Executes mission plans on simulated robots.

    What an action means depends on the robot, so each one needs a handler. A
    task whose action has none fails: nothing was done.
    """

    def __init__(self, backend, handlers: Optional[Dict[str, ActionHandler]] = None):
        """Initialize executor.

        Args:
            backend: SimulatorBackend instance
            handlers: Action name -> function that carries it out
        """
        self._backend = backend
        self._handlers = dict(handlers or {})
        self._current_mission: Optional[MissionPlan] = None
        self._current_task: Optional[Task] = None
        self._status = MissionStatus.PLANNING
        self._execution_log: List[Dict[str, Any]] = []

    def execute_plan(self, plan: MissionPlan) -> None:
        """Execute mission plan.

        Args:
            plan: Mission plan to execute
        """
        self._current_mission = plan
        self._status = MissionStatus.EXECUTING

        logger.info(f"Starting mission execution: {plan.mission_id}")

        self._run(plan)

    def _run(self, plan: MissionPlan) -> None:
        """Execute tasks as their dependencies are met, until paused or aborted."""
        while self._status == MissionStatus.EXECUTING:
            task = plan.get_next_ready_task()
            if task is None:
                break
            self._current_task = task
            self._execute_task(task)
        self._current_task = None

        completed = plan.get_completed_count()
        if self._status != MissionStatus.EXECUTING:
            logger.info(f"Mission {self._status.value}: {plan.mission_id}")
            return
        for task in plan.tasks:
            if task.status == TaskStatus.PENDING:
                task.status = TaskStatus.SKIPPED
                task.error = "a task it depends on did not complete"

        # An empty plan accomplished nothing
        if plan.tasks and completed == len(plan.tasks):
            self._status = MissionStatus.COMPLETED
            logger.info(f"Mission completed: {plan.mission_id}")
        else:
            self._status = MissionStatus.FAILED
            logger.error(f"Mission failed: {completed}/{len(plan.tasks)} tasks completed")

    def _execute_task(self, task: Task) -> None:
        """Execute a single task.

        Args:
            task: Task to execute
        """
        task.status = TaskStatus.ACTIVE
        task.start_time = datetime.now().timestamp()

        logger.info(f"Executing task: {task.name}")

        try:
            handler = self._handlers.get(task.action)
            if handler is None:
                raise NotImplementedError(f"no handler for action '{task.action}'")
            assert self._current_mission is not None
            result = handler(self._backend, self._current_mission.robot_name, task)

            task.status = TaskStatus.COMPLETED
            task.result = {"success": True, **(result or {})}

            logger.info(f"Task completed: {task.name}")

        except Exception as e:
            task.status = TaskStatus.FAILED
            task.error = str(e)

            logger.error(f"Task failed: {task.name} - {str(e)}")

        finally:
            task.end_time = datetime.now().timestamp()

    def get_status(self) -> Dict[str, Any]:
        """Get current mission status.

        Returns:
            Status dictionary
        """
        if not self._current_mission:
            return {"status": "no_mission"}

        return {
            "mission_id": self._current_mission.mission_id,
            "status": self._status.value,
            "tasks_completed": self._current_mission.get_completed_count(),
            "tasks_total": len(self._current_mission.tasks),
            "current_task": self._current_task.task_id if self._current_task else None,
        }

    def pause(self) -> None:
        """Pause the mission once the current task has finished."""
        self._status = MissionStatus.PAUSED
        logger.info("Mission paused")

    def resume(self) -> None:
        """Resume mission execution."""
        if self._status == MissionStatus.PAUSED:
            self._status = MissionStatus.EXECUTING
            logger.info("Mission resumed")
            if self._current_mission is not None and self._current_task is None:
                self._run(self._current_mission)

    def abort(self) -> None:
        """Abort mission."""
        self._status = MissionStatus.ABORTED
        logger.info("Mission aborted")

    def get_execution_log(self) -> List[Dict[str, Any]]:
        """Get execution log.

        Returns:
            List of log entries
        """
        if not self._current_mission:
            return []

        return [
            {
                "task_id": task.task_id,
                "name": task.name,
                "status": task.status.value,
                "duration_sec": (
                    (task.end_time - task.start_time) if task.start_time and task.end_time else None
                ),
                "error": task.error,
            }
            for task in self._current_mission.tasks
        ]
