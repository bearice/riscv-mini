"""One target registry and execution convention for all project builds."""
import argparse
import importlib
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import sys
sys.path[:0] = [str(Path(__file__).resolve().parents[2]), str(Path(__file__).resolve().parents[2] / 'scripts')]
from scripts.modular import arguments
from scripts.modular.storage import canonical, digest, read, write
from scripts.modular import machines

CORE = ('system', 'bios', 'bootloader', 'hal-sdk', 'cpu', 'soc-description', 'gateware')
BACKENDS = {'cpu-gcb':'cpu_gcb', 'cpu-qualification':'cpu_qualification', 'matrix':'matrix',
            'linux':'linux', 'busybox':'busybox', 'uboot':'uboot', 'opensbi':'opensbi',
            'payload':'payload', 'doom':'doom', 'gwbasic':'gwbasic', 'nyancat':'nyancat'}
# Targets one machine's backend owns outright; there is no 20K fallback.
MACHINE_TARGETS = {'router-package': ('router_package', 'mega138k_ae350')}


def backend_module(machine, name):
    """Backend handlers live in the machine package; only shared CPU helpers
    fall back to scripts.builders. This is the same resolution the dispatch
    performs, so tests can mirror it."""
    dotted = 'scripts.modular.machines.%s.%s' % (machine, name)
    if importlib.util.find_spec(dotted) is not None:
        return importlib.import_module(dotted)
    return importlib.import_module('scripts.builders.' + name)


def add_targets(parser):
    sub = parser.add_subparsers(dest='target', required=True)
    for name in (*CORE, *BACKENDS, *MACHINE_TARGETS, 'machine-description'):
        target = sub.add_parser(name)
        target.add_argument('--machine', choices=machines.MACHINES,
                            help='Machine selection; omitted means the original 20K')
        target.add_argument('--hardware', default='current', help='Exact system/ref or archived hardware inputs')
        target.add_argument('--output-dir', type=Path, help='Optional output view; default output is managed under build/')
        target.add_argument('--dry-run', action='store_true', help='Resolve a plan without executing build tools')
        target.add_argument('--purpose', default='candidate', help='Purpose recorded with this build request')
        target.add_argument('--workspace', default='default', help='Reusable work area name; use a different name for independent experiments')
        target.add_argument('--sudo', action='store_true', default=argparse.SUPPRESS, help='Use sudo only for privileged operations if needed')
        if name == 'gateware':
            target.add_argument('--pnr-mode', choices=('auto', 'full', 'place', 'pnr'), default='auto',
                                help='AE350: auto (default) reuses the workspace\'s compatible successful placement/routing, '
                                     'otherwise runs full; full forces a fresh implementation')
        if name == 'machine-description':
            continue
        if name in CORE:
            target.add_argument('--locked', type=Path)
            target.set_defaults(refresh_hardware=False)
            if name in ('system', 'gateware'):
                target.add_argument('--synthesize', action='store_true', help='Run Gowin PnR for changed hardware')
            else: target.set_defaults(synthesize=False)
            if name in ('system', 'bios'):
                target.add_argument('--source', type=Path, help='Application source; default resident BIOS')
            else: target.set_defaults(source=None)
        elif name in MACHINE_TARGETS:
            getattr(arguments, MACHINE_TARGETS[name][0])(target)
        else:
            getattr(arguments, BACKENDS[name])(target)


def execute(store, run, args):
    from scripts.modular.workspace import workspace_name
    run.result['workspace'] = workspace_name(getattr(args, 'workspace', 'default'))
    dry = args.command == 'plan' or args.dry_run
    machine = getattr(args, 'machine', None) or machines.LEGACY
    if machine not in machines.MACHINES:
        raise ValueError('Unknown machine: ' + str(machine))
    if machine == machines.PRIMARY and getattr(args, 'pnr_mode', 'auto') not in ('auto', 'full'):
        raise ValueError('--pnr-mode requires --machine ' + machines.AE350)
    if getattr(args, 'pnr_mode', 'auto') not in ('auto', 'full') and not args.synthesize:
        raise ValueError('--pnr-mode requires --synthesize')
    if not getattr(args, 'locked', None) and (args.target in ('system','cpu','soc-description','gateware','cpu-qualification') or
            machine == machines.AE350 and args.target == 'bootloader' and args.hardware == 'current'):
        from scripts.modular.ip.manager import ensure
        snapshot = ensure(store, run, machine, plan=dry)
        if dry:
            run.step(args.target, 'BUILD', reason='requires resolved vendor IP artifacts')
            run.finish(plan=True)
            return None
        args.resolved_machine_snapshot = snapshot
    if args.target in MACHINE_TARGETS and machine != MACHINE_TARGETS[args.target][1]:
        raise ValueError(args.target + ' requires --machine ' + MACHINE_TARGETS[args.target][1])
    if machine != machines.PRIMARY:
        return machines.execute(store, run, args, dry)

    if args.target == 'machine-description':
        raise ValueError('P0 machine-description requires --machine ' + machines.AE350
                         + '; 20K uses its existing soc-description')
    backend_parts = machines.part(machine, 'configuration')
    if getattr(args,'locked',None) and (args.source or args.synthesize or args.refresh_hardware):
        raise ValueError('--locked cannot be combined with source/configuration overrides')
    if args.target in BACKENDS:
        return backend(store, run, args, dry)
    system = machines.part(machine, 'system')
    import_legacy, bundle, git_commit, build_firmware_system = (
        system.import_legacy, system.bundle, system.git_commit, system.build_firmware_system)
    if args.locked:
        from scripts.modular.replay import locked_build
        ref=locked_build(store,args.locked,run,plan=dry);run.finish(system=ref)
        return ref
    hardware_build = args.target in ('system','soc-description','gateware','cpu') or args.refresh_hardware or args.synthesize
    if not hardware_build:
        if args.target=='cpu':
            ref=import_legacy(store,args.hardware,run);parts=read(store.path(ref)/'bundle.lock.json')['components']
            run.step('cpu','REUSE',parts['cpu']);run.finish(system=ref,artifact=parts['cpu']);return parts['cpu']
        return build_firmware_system(store,args.hardware,args.target,run,plan=dry,application=args.source)
    v, cpu = backend_parts.resolve(store,run,args,plan=dry)
    if args.target == 'cpu':
        run.finish(plan=dry, artifact=cpu); return cpu
    if dry and not cpu:
        for name in ('soc-description','bootloader','gateware','hal-sdk','bios'):
            run.step(name,'BUILD',reason='resolved hardware request; exact cache check occurs when upstream outputs exist')
            if args.target==name: break
        run.finish(plan=True);return None
    generate_soc = machines.part(machine, 'hardware').generate_soc
    build_gateware = machines.part(machine, 'hardware').build_gateware
    build_component = machines.part(machine, 'firmware').build_component
    soc = generate_soc(store,run,None,cpu,validation=v,plan=dry)
    if not soc:
        run.step('downstream','BUILD',reason='SoC description output required');run.finish(plan=True);return None
    if args.target=='soc-description':run.finish(artifact=soc);return soc
    boot = build_component(store,run,'bootloader',soc,plan=dry)
    if not boot:
        run.step('downstream','BUILD',reason='Bootloader output required');run.finish(plan=True);return None
    gate = build_gateware(store,run,soc,boot,synthesize=args.synthesize,plan=dry)
    if not gate:
        run.step('downstream','BUILD',reason='Gateware output required');run.finish(plan=True);return None
    if args.target=='gateware':run.finish(artifact=gate);return gate
    sdk = build_component(store,run,'hal-sdk',soc,plan=dry)
    if not sdk:
        run.step('bios','BUILD',reason='SDK output required');run.finish(plan=True);return None
    bios = build_component(store,run,'bios',soc,boot=boot,sdk=sdk,application=args.source,plan=dry)
    if dry:run.finish(plan=True);return None
    parts={'cpu':cpu,'soc-description':soc,'bootloader':boot,'gateware':gate,'hal-sdk':sdk,'bios':bios}
    ref=bundle(store,parts,v,dict(kind='current-source',commit=git_commit(store.root)),run)
    run.finish(system=ref);return ref


def backend(store, run, args, dry):
    name='cpu_generator' if args.target=='cpu' else BACKENDS[args.target]
    from scripts.modular.workspace import location, working
    machine = getattr(args, 'machine', None) or machines.LEGACY
    output = (args.output_dir or location(store, run, machine, args.target)).resolve()
    request={k:str(v) if isinstance(v,Path) else v for k,v in vars(args).items()}
    run.result.update(target=args.target, output_dir=str(output), resolved_request=request)
    run.save()
    if dry:
        run.step(args.target,'BUILD',reason='resolved backend request; no tools or source downloads executed')
        run.finish(plan=True);return None
    with working(store, run, machine, args.target, digest(request), path=output) as workspace:
        module=backend_module(machine, name)
        actual=SimpleNamespace(**vars(args));actual.output_dir=output
        actual.prepare_only=False;actual.record=False;actual.pack_only=False
        if args.target in ('opensbi','uboot'):
            system = machines.part(machine, 'system')
            import_legacy, materialize = system.import_legacy, system.materialize
            ref=import_legacy(store,args.hardware,run)
            view=store.build/'work/hardware-view'/ref['digest']
            actual.soc_dir=materialize(store,ref,view)
            if args.target == 'uboot':
                actual.without_video = not read(actual.soc_dir / 'validation.json')['features']['video']
            run.result['system']=ref
        output.mkdir(parents=True,exist_ok=True)
        write(output/'build.lock.json',dict(schema=1,target=args.target,request=request))
        if args.target=='opensbi':module.COMMANDS.clear()
        module.build(actual,run=run)
        if args.target in ('linux','busybox','opensbi'):
            from scripts.modular.executor import execute
            roles={'linux':('cc','make','clang','lld','dtc'),
                   'busybox':('cc','make','riscv64-elf-gcc'),
                   'opensbi':('cc','make','clang','lld','dtc')}
            execute(output/'build.sh', ['--package-only'] if getattr(args,'rootfs_only',False) else (),
                    required=roles[args.target],run=run)
            actual.record=True;actual.pack_only=True
            if args.target=='opensbi':module.pack_output(output,actual.osb_name)
            else:module.build(actual,run=run)
        # Upstream object/source trees stay mutable; snapshot only their
        # top-level delivery files after the backend has completed successfully.
        from scripts.modular.storage import file_hash
        delivery = {p.name: p for p in output.iterdir() if p.is_file()
                    and p.name not in ('.lock', 'workspace.json', 'build.ninja')
                    and not p.name.startswith('.ninja')
                    and p.suffix not in ('.o', '.d', '.tmp')}
        config = dict(format='backend-output-snapshot', target=args.target, request=request,
                      files={name: file_hash(path) for name, path in delivery.items()})
        files = {'outputs/' + name: path for name, path in delivery.items()}
        files['backend.lock.json'] = canonical(config)
        deps = {'system': run.result['system']} if 'system' in run.result else {}
        artifact = store.publish('backend/' + args.target, digest(config), files, config=config, dependencies=deps)
        workspace.success(artifact)
        run.finish(output_dir=str(output), artifact=artifact);return None



def output_view(store,run,args,ref):
    if not args.output_dir or not ref:return
    if ref['component']!='system':
        import shutil
        shutil.copytree(store.path(ref),args.output_dir.resolve(),dirs_exist_ok=True)
        run.result['output_dir']=str(args.output_dir.resolve());run.save();return
    machine = machines.system_machine(store, ref)
    materialize = machines.part(machine, 'system').materialize
    from scripts.tools.build_records import source_identity, register, now, write_json
    output=materialize(store,ref,args.output_dir.resolve())
    source=source_identity(store.root);source.update(kind='working-tree-hashes',created_at=now())
    record=register(output,'build',source,root=store.root)
    write_json(output/'build-info.json',dict(id=record['id'],status=record['status'],source=source))
    run.result['output_dir']=str(output);run.result['build_id']=record['id'];run.save()
