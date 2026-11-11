import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'desktop'))
from desktop_launcher import DesktopService,stop_service,http_json,read_instance,SERVICE_ID,run_tray


class LifecycleTests(unittest.TestCase):
    def test_tray_close_reopen_and_exit(self):
        import threading
        from types import SimpleNamespace
        from pystray import Menu, MenuItem
        callbacks=[]
        class Event:
            def __iadd__(self, callback):
                callbacks.append(callback)
                return self
        window=Mock()
        window.events=SimpleNamespace(closing=Event())
        service=Mock(url='http://127.0.0.1:8788',stopping=threading.Event())
        service.begin_shutdown.side_effect=service.stopping.set
        icon=Mock(visible=True)
        def webview_start(**kwargs):
            self.assertFalse(callbacks[0]())
            window.hide.assert_called_once()
            service.begin_shutdown.assert_not_called()
            menu=tray.Icon.call_args.kwargs['menu']
            menu.items[0](icon)
            window.show.assert_called_once()
            window.restore.assert_called_once()
            with patch('desktop_launcher.dialog',return_value=True):
                menu.items[1](icon)
                self.assertTrue(service.stopping.wait(2))
            self.assertTrue(callbacks[0]())
        tray=SimpleNamespace(Icon=Mock(return_value=icon),Menu=Menu,MenuItem=MenuItem)
        web=SimpleNamespace(create_window=Mock(return_value=window),start=webview_start)
        with patch.dict(sys.modules,{'pystray':tray,'webview':web}):
            run_tray(service)
        icon.run_detached.assert_called_once()
        icon.stop.assert_called_once()
        service.close.assert_called_once()

    def test_isolated_start_health_shutdown_and_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);service=DesktopService(root,0)
            self.assertTrue(service.start())
            try:
                health=http_json(service.url+'/api/v1/health')
                self.assertEqual(health['serviceId'],SERVICE_ID)
                self.assertTrue(health['ready'])
                self.assertEqual(http_json(service.url+'/api/v1/status')['items'],[])
                # Match the desktop window's shutdown watcher without loading a GUI in unit tests.
                import threading
                watcher=threading.Thread(target=lambda:(service.stopping.wait(),service.close()))
                watcher.start()
                messages=[]
                code=stop_service(root,confirm=lambda *a,**kw:True,notify=lambda text:messages.append(text))
                watcher.join(5)
                self.assertEqual(code,0);self.assertFalse(watcher.is_alive())
                self.assertFalse(read_instance(root))
                self.assertIn('晋安恒东手机壳搬货.exe',messages[-1])
            finally:service.close()
            restarted=DesktopService(root,0)
            try:self.assertTrue(restarted.start())
            finally:restarted.close()
