"""Plugin-owned composition/constraints; no dependency on fireclaw_core."""
from copy import deepcopy


def prepare(arguments, binding):
    values = binding.goal(dict(arguments))
    team = values['robot_ids']
    goal = values['reference_goal']
    destination = (f"{goal['frame_id']} 坐标 ({goal['x']}, {goal['y']})，"
                   f"目标朝向 {goal['yaw']} rad")
    def role(index):
        if index == 0:
            return f"作为领航，带领 {', '.join(team[1:])}，"
        if index == 1:
            return f"跟随领航 {team[0]}，"
        return f"由 {team[0]} 领航，跟随前车 {team[index - 1]}，"

    return {'intent': 'formation', 'knowledge_refs': [], 'nodes': [
        {'node_id': f'formation_{index + 1}', 'robot_id': identity,
         'task_type': 'formation', 'capability_required': 'formation',
         'command': role(index) + f"使用 {values['profile_id']} 编队前往 {destination}。",
         'completion_goal': '领航抵达共同目标、队形达标并确认全队停稳。',
         'target': {'frame_id': 'map', 'parameters': deepcopy(values)},
         'depends_on': [], 'execution_mode': 'parallel', 'belief_assumptions': []}
        for index, identity in enumerate(team)]}


def prepare_sequence(arguments, binding):
    """Compile ordered shared operations without asking the model to clone nodes."""
    if not isinstance(arguments, dict) or set(arguments) != {'operations'}:
        raise ValueError('Expected exactly operations')
    operations = arguments['operations']
    if not isinstance(operations, list) or not 2 <= len(operations) <= 8:
        raise ValueError('Expected 2 to 8 ordered formation operations')
    values = [binding.goal(operation) for operation in operations]
    if any(v['robot_ids'] != values[0]['robot_ids'] for v in values):
        raise ValueError('All stages in one formation sequence require the same ordered robot_ids')
    if len({value['operation_id'] for value in values}) != len(values):
        raise ValueError('Every formation stage requires a distinct operation_id')
    nodes, previous = [], []
    for stage, value in enumerate(values):
        if len(value['robot_ids']) == 3:
            value['sequence'] = dict(id=values[0]['operation_id'], index=stage, count=len(values))
        team = prepare(value, binding)['nodes']
        for member, node in enumerate(team):
            node['node_id'] = f'formation_{stage + 1}_{member + 1}'
            node['depends_on'] = list(previous)
        nodes.extend(team)
        previous = [node['node_id'] for node in team]
    return {'intent': 'formation', 'knowledge_refs': [], 'nodes': nodes}


def validate_plan(payload, binding):
    groups, errors = [], []
    for task in payload.get('subtasks', []):
        if task.get('task_type') != 'formation':
            continue
        target = task.get('target', {})
        if target.get('pose') is not None:
            errors.append('Formation uses a shared reference; omit participant target.pose.')
        parameters = target.get('parameters', {})
        try:
            binding.goal(parameters)
        except (TypeError, ValueError) as exc:
            errors.append('Invalid formation parameters: ' + str(exc))
            continue
        group = next((group for group in groups if group[0]['target']['parameters'] == parameters), None)
        if group is None:
            group = []
            groups.append(group)
        group.append(task)
    assigned, sequences = {}, {}
    for group in groups:
        actual = [task.get('robot_id') for task in group]
        expected = group[0]['target']['parameters']['robot_ids']
        seq = group[0]['target']['parameters'].get('sequence')
        if seq:
            sequences.setdefault(seq['id'], []).append((group[0].get('execution_group'), seq, expected))
        if (len(actual) != len(expected) or set(actual) != set(expected)
                or len({task.get('execution_group') for task in group}) != 1):
            errors.append(f'Formation requires exactly {len(expected)} parallel nodes, one per participant '
                          f'{expected}, with identical target.parameters; got {actual}.')
        busy = assigned.setdefault(group[0].get('execution_group'), set())
        if busy.intersection(expected):
            errors.append('Formation operations sharing participants require sequential execution groups.')
        busy.update(expected)
    for stages in sequences.values():
        if (not all(type(group) is int for group, _, _ in stages)
                or len({group for group, _, _ in stages}) != len(stages)
                or any(seq['index'] != i or seq['count'] != len(stages) or members != stages[0][2]
                       for i, (_, seq, members) in enumerate(sorted(stages, key=lambda stage: stage[0])))):
            errors.append('Formation sequence metadata must match the ordered stages and team.')
    if len({group[0]['target']['parameters']['operation_id'] for group in groups}) != len(groups):
        errors.append('Every formation stage requires a distinct operation_id.')
    return errors
