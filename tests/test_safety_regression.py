import sys,tempfile,os,unittest
from unittest.mock import patch
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from monitoring import AccessControl, AlarmManager, HealthMonitor, InventoryMonitor
from monitoring.storage import SQLiteStore
from gateway import Gateway
import registry

class MonitoringTests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
  self.store=SQLiteStore(os.path.join(self.tmp.name,'test.db'))
  users={'nurse_a':{'role':'nurse','cabinets':['A']},'admin':{'role':'admin','cabinets':None}}
  roles={'nurse':['view_alarms','view_inventory','view_history'], 'admin':['view_alarms','view_inventory','view_history','send_information']}
  self.access=AccessControl(self.store,users,roles,registry.CABINETS)
  self.alarm=AlarmManager(self.store,self.access,registry.CABINETS)
  self.health=HealthMonitor(self.store,registry.CABINETS,15)
  self.inv=InventoryMonitor(self.store,self.access,registry.CABINETS,{'insulin':5,'morphine':3},self.health)
  self.g=Gateway(self.store,self.alarm,self.health,self.inv,self.access,{'insulin':5,'morphine':3},('Critical','Warning','Info'))
 def msg(self,id='e1',type='alarm',payload=None,seq=1):
  return {'version':1,'event_id':id,'cabinet_id':'A','type':type,'occurred_at':100,'sequence':seq,'payload':payload if payload is not None else {'alarm_id':'drawer_jam','severity':'Critical','state':'raised'}}
 def test_01_valid_alarm(self):
  r=self.g.receive_message(self.msg(),100); a=self.alarm.list_alarms('admin','Ward 1',now=100)
  print('01:',r,[(x['state'],x['severity']) for x in a]); self.assertEqual((r['accepted'],r['applied'],a[0]['state'],a[0]['severity']),(True,True,'Active','Critical'))
 def test_02_bad_severity(self):
  self.g.receive_message(self.msg('baseline','status',{}),100)
  r=self.g.receive_message(self.msg(payload={'alarm_id':'jam','severity':'Emergency','state':'raised'}),110)
  s=self.health.get_cabinet_status('A',now=110); a=self.alarm.list_alarms('admin','Ward 1',now=110)
  print('02:',r,'last=',s['last_valid_update'],'alarms=',len(a)); self.assertFalse(r['accepted']); self.assertEqual(s['last_valid_update'],100); self.assertEqual(a,[])
 def test_03_timeout(self):
  self.g.receive_message(self.msg('inv','inventory',{'quantities':{'insulin':4}},1),100)
  a=self.health.get_cabinet_status('A',114); b=self.health.get_cabinet_status('A',115); v=self.inv.get_inventory('admin',['A'],now=115)[0]
  print('03:',a['communication_status'],b['communication_status'],'stale=',v['stale']); self.assertEqual((a['communication_status'],b['communication_status'],v['stale']),('Connected','Communication Lost',True))
 def test_04_order(self):
  a=self.g.receive_message(self.msg('new','inventory',{'quantities':{'insulin':4}},10),100)
  b=self.g.receive_message(self.msg('old','inventory',{'quantities':{'insulin':8}},9),101)
  v=self.inv.get_inventory('admin',['A'],now=101)[0]; q=next(x['quantity'] for x in v['items'] if x['medication_id']=='insulin')
  print('04:',a,b,'insulin=',q); self.assertFalse(b['applied']); self.assertEqual(q,4)
 def test_05_denied_history(self):
  m=self.msg('b'); m['cabinet_id']='B'; self.g.receive_message(m,100); r=self.g.get_history('nurse_a','B',now=100)
  print('05:',r); self.assertEqual(r,{'status':'denied','rows':[]})
 def test_06_confirmed(self):
  self.g.set_transport(lambda cabinet,request,timeout:{'request_id':request['request_id'],'result':'confirmed'})
  r=self.g.send_information('admin','A','refill approved',now=100); rows=self.store.query_events('A','outbound')
  print('06:',r,'history outcome=',rows[0]['payload']['outcome']); self.assertEqual(r,'Confirmed'); self.assertEqual(rows[0]['payload']['outcome'],'Confirmed')
 def test_07_timeout(self):
  self.g.set_transport(lambda cabinet,request,timeout:None)
  r=self.g.send_information('admin','A','refill approved',now=100)
  print('07:',r,'timeout=3s'); self.assertEqual(r,'Uncertain')
 def test_08_failed_processing_retry(self):
  msg=self.msg(); real=self.alarm.apply_alarm
  with patch.object(self.alarm,'apply_alarm',side_effect=OSError('injected failure')):
   with self.assertRaises(OSError): self.g.receive_message(msg,100)
  retry=self.g.receive_message(msg,101); alarms=self.alarm.list_alarms('admin','Ward 1',now=101)
  print('08: first=OSError retry=',retry,'active alarms=',len(alarms)); self.assertTrue(retry.get('applied',False),'Retry reported duplicate and alarm was not applied')
 def test_09_failure_after_alarm_write_rolls_back(self):
  msg=self.msg(); original=self.alarm.apply_alarm
  def fail_after_write(*args, **kwargs):
   original(*args, **kwargs)
   raise OSError('failure after alarm write')
  with patch.object(self.alarm, 'apply_alarm', side_effect=fail_after_write):
   with self.assertRaises(OSError): self.g.receive_message(msg,100)
  self.assertEqual(self.store.query_events('A','alarm'), [])
  self.assertEqual(self.alarm.list_alarms('admin','Ward 1',now=101), [])
  self.assertIsNone(self.health.get_cabinet_status('A',101)['last_valid_update'])
  self.assertTrue(self.g.receive_message(msg,101)['applied'])
 def test_10_successful_duplicate_does_not_reapply(self):
  msg=self.msg(); self.g.receive_message(msg,100)
  with patch.object(self.alarm,'apply_alarm',side_effect=AssertionError('must not reapply')):
   self.assertEqual(self.g.receive_message(msg,101),{'accepted':True,'duplicate':True})
  self.assertEqual(len(self.store.query_events('A','alarm')),1)
if __name__=='__main__': unittest.main(verbosity=2)
