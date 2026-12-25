import pytest

import main
from libs.servo import Servo
from conftest import FakeOLED, ScriptedSensor


class TestParametrosConfigurados:
    def test_parametros_perfil_unico_pla_petg(self):
        assert main.TEMP_ON == 50.0
        assert main.TEMP_OFF == 52.5
        assert main.TEMP_MEDIO == 50.5
        assert main.TEMP_ALERTA == 56.0
        assert main.TEMP_CRITICA == 60.0
        assert main.HUM_ON == 22
        assert main.HUM_OFF == 18
        assert main.EXAUSTOR_MAX_TIME == 60
        assert main.EXAUSTOR_COOLDOWN == 300
        assert main.SERVO_OPEN == 50
        assert main.SERVO_CLOSE == 148


class TestControleTermicoPTC:
    def test_histerese_completa_ptc(self, controller, hw):
        # Partida fria: liga PTC abaixo/igual a 50.0 °C
        assert controller.atualizar(26.0, 15.0) == "OK"
        assert controller.ptc_ligado is True
        assert hw.ptc_pin.state == 1

        # Subindo dentro da faixa de histerese (50.1 a 52.4 °C): mantém ligado sem reacionar
        hw.events.clear()
        controller.atualizar(51.2, 15.0)
        controller.atualizar(52.4, 15.0)
        assert controller.ptc_ligado is True
        assert "ptc:1" not in hw.events

        # Atingiu teto (52.5 °C): desliga PTC
        controller.atualizar(52.5, 15.0)
        assert controller.ptc_ligado is False
        assert hw.ptc_pin.state == 0

        # Esfriando dentro da faixa (52.4 a 50.1 °C): permanece desligado
        controller.atualizar(51.0, 15.0)
        controller.atualizar(50.1, 15.0)
        assert controller.ptc_ligado is False
        assert hw.ptc_pin.state == 0

        # Tocou no piso (50.0 °C): religa PTC
        controller.atualizar(50.0, 15.0)
        assert controller.ptc_ligado is True
        assert hw.ptc_pin.state == 1


class TestPurgaExaustorECooldown:
    def test_nao_abre_exaustor_com_camara_fria_mesmo_umida(self, controller, hw):
        controller.atualizar(45.0, 40.0)
        controller.atualizar(50.4, 35.0)
        assert controller.exaustor_ligado is False
        assert hw.exaustor_pin.state == 0

    def test_ordem_fisica_acionamento_servo_e_ventoinha(self, controller, hw, clock):
        hw.events.clear()
        # Abre purga
        controller.atualizar(51.0, 25.0)
        assert controller.exaustor_ligado is True
        assert hw.events == [f"servo:{main.SERVO_OPEN}", "sleep:1", "exaustor:1"]

        # Fecha purga por queda de umidade
        hw.events.clear()
        clock.advance(20)
        controller.atualizar(51.0, 18.0)
        assert controller.exaustor_ligado is False
        assert hw.events == ["exaustor:0", f"servo:{main.SERVO_CLOSE}", "sleep:1"]

    def test_desliga_exaustor_pelo_teto_de_60s_e_respeita_cooldown_de_300s(
        self, controller, hw, clock
    ):
        # Liga exaustor em t=1000 (após sleep(1) do servo, exaustor_inicio = 1001)
        controller.atualizar(51.0, 28.0)
        assert controller.exaustor_ligado is True

        # Aos 59s de ventoinha ligada e umidade ainda alta (25%): continua ligado
        clock.advance(59)
        controller.atualizar(51.0, 25.0)
        assert controller.exaustor_ligado is True

        # Aos 60s de ventoinha ligada: desliga pelo teto e inicia cooldown
        clock.advance(1)
        controller.atualizar(51.0, 25.0)
        assert controller.exaustor_ligado is False
        assert hw.exaustor_pin.state == 0
        assert controller.em_cooldown() is True

        # 1s, 120s e 299s após desligar: NÃO pode religar mesmo com 30% de umidade!
        for delta in (1, 119, 179):  # acumulado: 1s, 120s, 299s
            clock.advance(delta)
            controller.atualizar(51.5, 30.0)
            assert controller.exaustor_ligado is False

        # Exatamente aos 300s de cooldown completo: libera nova purga!
        clock.advance(1)  # acumulado: 300s
        controller.atualizar(51.5, 30.0)
        assert controller.exaustor_ligado is True
        assert hw.exaustor_pin.state == 1


class TestSegurancaTermicaDoisNiveis:
    def test_nivel_1_alerta_termico_ignora_cooldown_e_retoma_ao_esfriar(
        self, controller, hw, clock
    ):
        # Faz uma purga rápida para colocar o sistema em cooldown e liga o PTC
        controller.atualizar(50.0, 25.0)  # Liga PTC
        controller.atualizar(50.6, 25.0)  # Liga exaustor
        clock.advance(10)
        controller.atualizar(50.0, 17.0)  # Fecha exaustor (entra em cooldown) e mantém PTC ON
        assert controller.ptc_ligado is True
        assert controller.em_cooldown() is True

        # Pico de inércia térmica chega a 56.0 °C (mesmo em cooldown e umidade baixa 14%)
        clock.advance(15)
        res = controller.atualizar(56.2, 14.0)
        assert res == "OK"
        assert controller.alerta_termico is True
        assert controller.ptc_ligado is False
        assert hw.ptc_pin.state == 0
        assert controller.exaustor_ligado is True
        assert hw.exaustor_pin.state == 1

        # Passam 90s (> 60s do teto normal), mas temperatura ainda está em 53.5 °C (> TEMP_OFF):
        # Exaustor NÃO pode fechar enquanto não baixar para <= 52.5 °C!
        clock.advance(90)
        controller.atualizar(53.5, 12.0)
        assert controller.alerta_termico is True
        assert controller.exaustor_ligado is True

        # Baixou para 52.5 °C (<= TEMP_OFF): sai do alerta, fecha exaustor e segue operação
        clock.advance(10)
        controller.atualizar(52.5, 12.0)
        assert controller.alerta_termico is False
        assert controller.exaustor_ligado is False
        assert controller.em_cooldown() is True

    def test_nivel_2_corte_critico_aos_60_graus(self, controller, hw):
        controller.atualizar(49.0, 20.0)
        assert controller.ptc_ligado is True

        res = controller.atualizar(60.0, 20.0)
        assert res == "CORTE_CRITICO"
        assert controller.corte_critico is True
        assert controller.ptc_ligado is False
        assert hw.ptc_pin.state == 0


class TestSensorEFalhasI2C:
    def test_read_aht20_trata_busy_e_excecao_sem_quebrar(self):
        sensor = ScriptedSensor([(51.2, 20.5), None, OSError("I2C timeout")])
        assert main.read_AHT20(sensor) == (51.2, 20.5)
        assert main.read_AHT20(sensor) == (None, None)
        assert main.read_AHT20(sensor) == (None, None)

    def test_tolera_4_falhas_e_aborta_na_quinta_consecutiva(self, controller):
        for _ in range(4):
            assert controller.atualizar(None, None) == "FALHA_LEITURA"

        # Uma leitura válida zera a contagem de falhas consecutivas
        assert controller.atualizar(51.0, 20.0) == "OK"
        assert controller.falhas_sensor == 0

        # 5 falhas seguidas devem disparar RuntimeError para acionar o bloco finally
        for _ in range(4):
            assert controller.atualizar(None, None) == "FALHA_LEITURA"

        with pytest.raises(RuntimeError, match="AHT20"):
            controller.atualizar(None, None)


class TestLoopIntegradoEOLED:
    def test_formatar_tempo(self):
        assert main.formatar_tempo(0) == "00:00:00"
        assert main.formatar_tempo(65) == "00:01:05"
        assert main.formatar_tempo(3661) == "01:01:01"
        assert main.formatar_tempo(36000) == "10:00:00"

    def test_textos_oled_cabem_em_16_colunas_e_atualizam_em_frame_unico(self):
        oled = FakeOLED()
        main.atualizar_oled(
            oled=oled,
            temperatura=51.8,
            umidade=21.4,
            ptc_ligado=True,
            exaustor_ligado=False,
            alerta_termico=False,
            tempo_total=7325,
            spinner_char="/",
        )
        assert oled.fill_count == 1
        assert oled.show_count == 1
        for texto, x, _y in oled.frames[-1]:
            # Fonte 8x8 em tela de 128px comporta até 16 caracteres a partir de x=0
            assert x + len(texto) * 8 <= 128, f"Texto estoura largura do OLED: {texto!r}"

        # Verifica tela de alerta térmico e tela de erro crítico
        main.atualizar_oled(oled, 56.5, 19.0, False, True, True, 120, "-")
        textos_alerta = [t for t, _, _ in oled.frames[-1]]
        assert "Exaust: ALERTA" in textos_alerta

        main.exibir_erro_critico_oled(oled, 60.4)
        for texto, x, _y in oled.frames[-1]:
            assert x + len(texto) * 8 <= 128, f"Erro crítico estoura OLED: {texto!r}"

    def test_executar_secadora_encerra_com_seguranca_em_corte_critico(self, hw, clock):
        sensor = ScriptedSensor(
            [
                (48.0, 20.0),  # Liga PTC
                (51.0, 25.0),  # Liga Exaustor
                (60.5, 22.0),  # Dispara CORTE_CRITICO e sai do loop
            ]
        )

        main.executar_secadora(
            sensor_aht20=sensor,
            oled=hw.oled,
            servo=hw.servo,
            ptc=hw.ptc_pin,
            exaustor=hw.exaustor_pin,
            time_fn=clock,
            sleep_fn=clock.sleep,
        )

        # Garante que o bloco finally desligou PTC, exaustor, fechou o duto e parou o PWM do servo
        assert hw.ptc_pin.state == 0
        assert hw.exaustor_pin.state == 0
        assert hw.servo.angle == main.SERVO_CLOSE
        assert hw.servo.stopped is True
        textos_finais = [t for t, _, _ in hw.oled.frames[-1]]
        assert "ERRO SEGURANCA!" in textos_finais

    def test_executar_secadora_desliga_tudo_no_finally_em_falha_grave_sensor(
        self, hw, clock
    ):
        sensor = ScriptedSensor(
            [
                (48.0, 20.0),  # Liga PTC
                None,
                None,
                None,
                None,
                None,  # 5ª falha consecutiva -> RuntimeError
            ]
        )

        with pytest.raises(RuntimeError, match="AHT20"):
            main.executar_secadora(
                sensor_aht20=sensor,
                oled=hw.oled,
                servo=hw.servo,
                ptc=hw.ptc_pin,
                exaustor=hw.exaustor_pin,
                time_fn=clock,
                sleep_fn=clock.sleep,
            )

        assert hw.ptc_pin.state == 0
        assert hw.exaustor_pin.state == 0
        assert hw.servo.angle == main.SERVO_CLOSE
        assert hw.servo.stopped is True


class TestDriverServo:
    def test_conversao_angulo_duty_pwm(self):
        servo = Servo(pin=15)
        servo.move(main.SERVO_OPEN)
        duty_open = servo._Servo__motor.duty_u16()
        assert 1802 <= duty_open <= 7864

        servo.move(main.SERVO_CLOSE)
        duty_close = servo._Servo__motor.duty_u16()
        assert 1802 <= duty_close <= 7864
        assert duty_close > duty_open

        servo.stop()
        assert servo._Servo__motor.deinitialized is True
